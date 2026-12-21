import datetime
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import zoneinfo
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import buildings, engine, expressions, middleware, nodes, recipes, templating, transform, worker
from .buildings import BuildingError
from .models import Connection, Event, Folder, Run, RunStep, Secret, Settings, Workflow

TH_MANIFEST = {
    'protocol': '1', 'building': 'town-hall', 'name': 'Town Hall', 'instance': 'Cathedral',
    'authorize_url': 'https://th.test/switchboard/authorize',
    'token_url': 'https://th.test/switchboard/v1/token', 'api_base': 'https://th.test/switchboard/v1',
    'triggers': [
        {'type': 'volunteer.level_reached', 'title': 'Volunteer reached a level',
         'summary': '{person.name} reached level {level}',
         'fields': [{'key': 'person.name', 'type': 'string', 'example': 'Maria K.'},
                    {'key': 'person.email', 'type': 'string', 'example': 'maria@example.org'},
                    {'key': 'level', 'type': 'int', 'example': 3}]},
        {'type': 'shift.signed_up', 'title': 'Signed up for a shift',
         'fields': [{'key': 'person.name', 'type': 'string', 'example': 'Ana'},
                    {'key': 'person.email', 'type': 'string', 'example': 'ana@example.org'},
                    {'key': 'shift.starts_at', 'type': 'datetime', 'example': '2026-11-28T09:00:00-08:00'},
                    {'key': 'shift.ends_at', 'type': 'datetime', 'example': '2026-11-28T12:00:00-08:00'}]},
    ],
    'actions': [],
}
PV_MANIFEST = {
    'protocol': '1', 'building': 'pavilion', 'name': 'Pavilion', 'instance': 'Café',
    'authorize_url': 'https://pv.test/switchboard/authorize',
    'token_url': 'https://pv.test/switchboard/v1/token', 'api_base': 'https://pv.test/switchboard/v1',
    'triggers': [],
    'actions': [
        {'name': 'staff.find', 'kind': 'lookup', 'title': 'Find staff member', 'method': 'POST',
         'path': '/actions/staff.find',
         'params': [{'key': 'email', 'type': 'string', 'label': 'Email', 'required': True}],
         'output': [{'key': 'found', 'type': 'bool', 'example': True}, {'key': 'staff_id', 'type': 'string', 'example': '12'}]},
        {'name': 'staff.ensure', 'kind': 'action', 'title': 'Add staff member', 'path': '/actions/staff.ensure',
         'params': [{'key': 'name', 'type': 'string', 'label': 'Name', 'required': True},
                    {'key': 'email', 'type': 'string', 'label': 'Email', 'required': True}],
         'output': [{'key': 'staff_id', 'type': 'string', 'example': '12'}]},
        {'name': 'staff_card.issue', 'kind': 'action', 'title': 'Issue staff card', 'path': '/actions/staff_card.issue',
         'params': [{'key': 'staff_id', 'type': 'string', 'label': 'Staff member', 'required': True},
                    {'key': 'amount', 'type': 'money', 'label': 'Amount', 'required': True, 'min': 0.01, 'max': 9999.99},
                    {'key': 'label', 'type': 'string', 'label': 'Card label', 'max_length': 30},
                    {'key': 'replace_previous', 'type': 'bool', 'label': 'Replace their previous card'}],
         'output': [{'key': 'card_id', 'type': 'string', 'example': '7'}, {'key': 'amount', 'type': 'money', 'example': 10.0}]},
        {'name': 'shift.add', 'kind': 'action', 'title': 'Add shift', 'path': '/actions/shift.add',
         'params': [{'key': 'staff_id', 'type': 'string', 'label': 'Staff member', 'required': True},
                    {'key': 'starts_at', 'type': 'datetime', 'label': 'Starts', 'required': True},
                    {'key': 'ends_at', 'type': 'datetime', 'label': 'Ends', 'required': True}],
         'output': [{'key': 'shift_id', 'type': 'string', 'example': '3'}]},
    ],
}


class FakeWorld:
    """Stands in for `buildings._http`: answers by (method, url) and remembers every call."""

    def __init__(self):
        self.calls = []
        self.routes = {}

    def on(self, method, url, *answers):
        """Answers are (status, json) pairs, or exceptions; the last one repeats."""
        self.routes[(method, url)] = list(answers)

    def __call__(self, method, url, headers=None, body=None, timeout=None):
        try:
            parsed = json.loads(body) if body else None
        except ValueError:
            parsed = None
        self.calls.append({'method': method, 'url': url, 'headers': headers or {}, 'json': parsed,
                           'raw': body.decode() if body else ''})
        answers = self.routes.get((method, url))
        if not answers:
            return 404, b'{"error": {"code": "not_found", "message": "No such thing."}}'
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        status, data = answer
        return status, json.dumps(data).encode() if not isinstance(data, bytes) else data

    def to(self, url):
        return [c for c in self.calls if c['url'] == url]


def connect(manifest, host):
    connection = Connection(base_url=f'https://{host}', status=Connection.CONNECTED,
                            api_key_enc=buildings.crypto.encrypt('sbk_test'),
                            webhook_secret_enc=buildings.crypto.encrypt('hush'))
    buildings.apply_manifest(connection, json.loads(json.dumps(manifest)))
    connection.save()
    return connection


class Base(TestCase):
    def setUp(self):
        middleware._has_users = False
        self.user = get_user_model().objects.create_superuser('andrew', password='correct horse')
        self.client.force_login(self.user)
        self.world = FakeWorld()
        patcher = mock.patch.object(buildings, '_http', self.world)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.th = connect(TH_MANIFEST, 'th.test')
        self.pv = connect(PV_MANIFEST, 'pv.test')

    def recipe(self, recipe_id='staff-cards', enabled=True):
        name, description, steps = recipes.build(recipe_id, [self.th, self.pv])
        return Workflow.objects.create(name=name, description=description, steps=steps, enabled=enabled)

    def deliver(self, connection, envelope, secret='hush'):
        raw = json.dumps(envelope).encode()
        signature = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.client.post(reverse('building_hook', args=[connection.hook_token]), raw,
                                content_type='application/json', headers={'X-Switchboard-Signature': signature})

    def level_event(self, level=3, event_id='evt_1'):
        return {'id': event_id, 'type': 'volunteer.level_reached',
                'source': {'building': 'town-hall', 'instance': 'https://th.test'},
                'occurred_at': '2026-11-19T16:20:04-08:00',
                'subject': {'type': 'person', 'id': '42', 'email': 'maria@example.org'},
                'data': {'person': {'id': '42', 'name': 'Maria K.', 'email': 'maria@example.org'}, 'level': level}}


class TemplatingTests(TestCase):
    ctx = {'a': {'person': {'name': 'Maria', 'email': 'm@x.org'}, 'level': 3, 'found': False, 'tags': ['x', 'y']}}

    def test_single_token_keeps_its_type(self):
        self.assertEqual(templating.resolve('{{a.level}}', self.ctx), 3)
        self.assertIs(templating.resolve(' {{ a.found }} ', self.ctx), False)

    def test_text_with_tokens(self):
        self.assertEqual(templating.resolve('Meal card for {{a.person.name}} (L{{a.level}})', self.ctx),
                         'Meal card for Maria (L3)')
        self.assertEqual(templating.resolve('x{{a.nope.deeper}}y', self.ctx), 'xy')

    def test_secrets(self):
        self.assertEqual(templating.resolve('Bearer {{secret.BOT}}', {}, {'BOT': 't0k'}), 'Bearer t0k')

    def test_lookup_table(self):
        table = {'map': {'on': '{{a.level}}', 'rules': [
            {'op': 'lte', 'value': '2', 'then': '5'}, {'op': 'eq', 'value': '3', 'then': '10'},
            {'op': 'between', 'value': '4', 'value2': '9', 'then': '15'}], 'else': '1'}}
        for level, amount in ((1, '5'), (2, '5'), (3, '10'), (4, '15'), (9, '15'), (10, '1')):
            self.assertEqual(templating.resolve(table, {'a': {'level': level}}), amount, level)

    def test_compare(self):
        self.assertTrue(templating.compare('3', 'gte', 3))
        self.assertTrue(templating.compare('Server', 'eq', ' server '))
        self.assertTrue(templating.compare(True, 'eq', 'true'))
        self.assertTrue(templating.compare(['Cook', 'Server'], 'contains', 'server'))
        self.assertTrue(templating.compare('', 'empty'))
        self.assertFalse(templating.compare('abc', 'gt', 2))
        self.assertTrue(templating.compare('false', 'false'))

    def test_is_one_of(self):
        self.assertTrue(templating.compare('5', 'in', '4, 5,6'))
        self.assertTrue(templating.compare(5, 'in', '4\n5'))
        self.assertFalse(templating.compare('5', 'in', '4, 6'))
        self.assertTrue(templating.compare('5', 'not_in', '4, 6'))
        self.assertTrue(templating.compare('Cook', 'in', ['server', ' cook ']))
        self.assertTrue(templating.compare(['Cook', 'Driver'], 'in', 'driver, host'))
        self.assertFalse(templating.compare('5', 'in', ''))
        self.assertTrue(templating.compare('5', 'not_in', ''))

    def test_coerce(self):
        self.assertEqual(templating.coerce('$10', 'money'), 10.0)
        self.assertEqual(templating.coerce('4', 'int'), 4)
        self.assertIs(templating.coerce('true', 'bool'), True)
        self.assertIsNone(templating.coerce('', 'string'))
        with self.assertRaises(ValueError):
            templating.coerce('ten', 'money')

    def test_flatten_and_back(self):
        pairs = templating.flatten({'person': {'name': 'M'}, 'level': 3})
        self.assertEqual(pairs, [('person.name', 'M'), ('level', 3)])
        self.assertEqual(templating.unflatten(pairs), {'person': {'name': 'M'}, 'level': 3})


class EngineTests(Base):
    def test_staff_card_recipe_end_to_end(self):
        workflow = self.recipe()
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find', (200, {'found': True, 'staff_id': '12'}))
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff_card.issue',
                      (200, {'card_id': '7', 'amount': 10.0, 'label': 'Meal card for Maria K.', 'replaced': None}))
        response = self.deliver(self.th, self.level_event(level=3))
        self.assertEqual(response.status_code, 202)
        run = workflow.runs.get()
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual(run.trigger_label, 'Town Hall · Maria K. reached level 3')
        find, issue = self.world.to('https://pv.test/switchboard/v1/actions/staff.find')[0], \
            self.world.to('https://pv.test/switchboard/v1/actions/staff_card.issue')[0]
        self.assertEqual(find['json'], {'email': 'maria@example.org'})
        self.assertEqual(find['headers']['Authorization'], 'Bearer sbk_test')
        self.assertNotIn('Idempotency-Key', find['headers'])
        self.assertEqual(issue['json'], {'staff_id': '12', 'amount': 10.0, 'label': 'Volunteer meal card',
                                         'replace_previous': True})
        self.assertTrue(issue['headers']['Idempotency-Key'].startswith('sb_'))
        self.assertEqual([s.title for s in run.step_results.all()],
                         ['Volunteer reached a level', 'Find staff member', 'Filter', 'Switch', 'Issue staff card'])

    def test_amount_follows_the_level(self):
        self.recipe()
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find', (200, {'found': True, 'staff_id': '12'}))
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff_card.issue', (200, {'card_id': '7'}))
        for level, amount in ((1, 5.0), (4, 15.0)):
            self.deliver(self.th, self.level_event(level=level, event_id=f'evt_l{level}'))
            self.assertEqual(self.world.to('https://pv.test/switchboard/v1/actions/staff_card.issue')[-1]['json']['amount'], amount)

    def test_not_staff_stops_and_is_logged(self):
        workflow = self.recipe()
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find', (200, {'found': False}))
        self.deliver(self.th, self.level_event())
        run = workflow.runs.get()
        self.assertEqual(run.status, Run.STOPPED)
        self.assertEqual(self.world.to('https://pv.test/switchboard/v1/actions/staff_card.issue'), [])
        self.assertEqual([s.status for s in run.step_results.all()], ['ok', 'ok', 'stopped'])

    def test_duplicate_event_runs_once(self):
        workflow = self.recipe()
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find', (200, {'found': False}))
        self.deliver(self.th, self.level_event())
        again = self.deliver(self.th, self.level_event())
        self.assertTrue(again.json()['duplicate'])
        self.assertEqual(workflow.runs.count(), 1)
        self.assertEqual(Event.objects.count(), 1)

    def test_5xx_is_retried_then_fails_and_4xx_is_not(self):
        workflow = self.recipe()
        find = 'https://pv.test/switchboard/v1/actions/staff.find'
        self.world.on('POST', find, (503, {'error': {'code': 'server_error', 'message': 'Down for a moment.'}}))
        self.deliver(self.th, self.level_event())
        run = workflow.runs.get()
        self.assertEqual(run.status, Run.FAILED)
        self.assertEqual(len(self.world.to(find)), 3)
        self.assertIn('503 · Down for a moment. (after 3 tries)', run.error)
        self.assertEqual(run.failed_uid, workflow.steps[1]['uid'])

        self.world.calls.clear()
        self.world.on('POST', find, (422, {'error': {'code': 'invalid_params', 'message': 'Email is missing.'}}))
        self.deliver(self.th, self.level_event(event_id='evt_2'))
        self.assertEqual(len(self.world.to(find)), 1)
        self.assertEqual(workflow.runs.first().error, '422 · Email is missing.')

    def test_network_error_then_success(self):
        workflow = self.recipe()
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find',
                      BuildingError("Couldn't reach pv.test", retry=True), (200, {'found': False}))
        self.deliver(self.th, self.level_event())
        self.assertEqual(workflow.runs.get().status, Run.STOPPED)

    def test_retry_from_failed_step_keeps_the_idempotency_key(self):
        workflow = self.recipe()
        issue = 'https://pv.test/switchboard/v1/actions/staff_card.issue'
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find', (200, {'found': True, 'staff_id': '12'}))
        self.world.on('POST', issue, (500, {'error': {'code': 'server_error', 'message': 'Oops.'}}))
        self.deliver(self.th, self.level_event())
        run = workflow.runs.get()
        self.assertEqual((run.status, run.failed_uid), (Run.FAILED, workflow.steps[5]['uid']))
        first_key = self.world.to(issue)[0]['headers']['Idempotency-Key']
        finds = len(self.world.to('https://pv.test/switchboard/v1/actions/staff.find'))

        self.world.on('POST', issue, (200, {'card_id': '7'}))
        response = self.client.post(reverse('run_retry', args=[run.pk]))
        self.assertEqual(response.status_code, 302)
        run.refresh_from_db()
        self.assertEqual((run.status, run.retries), (Run.SUCCEEDED, 1))
        self.assertEqual(self.world.to(issue)[-1]['headers']['Idempotency-Key'], first_key)
        self.assertEqual(len(self.world.to('https://pv.test/switchboard/v1/actions/staff.find')), finds)
        self.assertEqual(run.step_results.count(), 5)

    def test_revoked_key_marks_the_building_broken(self):
        workflow = self.recipe()
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find',
                      (401, {'error': {'code': 'unauthorized', 'message': 'Unknown key.'}}))
        self.deliver(self.th, self.level_event())
        self.pv.refresh_from_db()
        self.assertEqual(self.pv.status, Connection.BROKEN)
        self.assertIn('Reconnect', workflow.runs.get().error)

    def test_missing_required_setting_fails_plainly(self):
        workflow = self.recipe()
        event = self.level_event()
        del event['data']['person']['email']
        self.deliver(self.th, event)
        self.assertEqual(workflow.runs.get().error, 'Email is empty. Check where this step gets it from.')

    def test_http_step_and_secrets_stay_out_of_the_log(self):
        secret = Secret(name='BOT')
        secret.set_value('t0p-s3cret')
        secret.save()
        workflow = Workflow.objects.create(name='Alerts', enabled=True, steps=[
            {'uid': 't', 'node': 'manual', 'params': {}},
            {'uid': 'h', 'node': 'http', 'params': {
                'method': 'POST', 'url': 'https://chat.test/send', 'headers': 'Authorization: Bearer {{secret.BOT}}',
                'body': '{"text": "Started by {{t.started_by}}"}'}},
        ])
        self.world.on('POST', 'https://chat.test/send', (200, {'ok': True, 'id': 9}))
        response = self.client.post(reverse('workflow_run', args=[workflow.pk]))
        self.assertEqual(response.status_code, 302)
        run = workflow.runs.get()
        self.assertEqual(run.status, Run.SUCCEEDED)
        call = self.world.to('https://chat.test/send')[0]
        self.assertEqual(call['headers']['Authorization'], 'Bearer t0p-s3cret')
        self.assertEqual(call['json'], {'text': 'Started by andrew'})
        self.assertEqual(run.context['h']['body'], {'ok': True, 'id': 9})
        self.assertNotIn('t0p-s3cret', json.dumps(run.step_results.get(index=1).sent))

    def test_failure_workflow_hears_about_failures_but_not_its_own(self):
        failing = self.recipe()
        alert = Workflow.objects.create(name='Tell someone', enabled=True, steps=[
            {'uid': 't', 'node': 'failure', 'params': {}},
            {'uid': 'h', 'node': 'http', 'params': {'method': 'POST', 'url': 'https://chat.test/send',
                                                     'body': '{{t.workflow.name}}: {{t.error}}'}},
        ])
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find',
                      (400, {'error': {'code': 'invalid_request', 'message': 'Nope.'}}))
        self.world.on('POST', 'https://chat.test/send', (500, b'down'))
        self.deliver(self.th, self.level_event())
        self.assertEqual(failing.runs.get().status, Run.FAILED)
        alert_run = alert.runs.get()
        self.assertEqual(alert_run.status, Run.FAILED)   # and that failure started nothing else
        self.assertEqual(Run.objects.count(), 2)
        self.assertEqual(self.world.to('https://chat.test/send')[0]['raw'], 'Staff card by volunteer level: 400 · Nope.')

    def test_a_workflow_chooses_where_its_failures_go(self):
        failing = self.recipe()
        listener = lambda name: Workflow.objects.create(name=name, enabled=True, steps=[  # noqa: E731
            {'uid': 't', 'node': 'failure', 'params': {}, 'next': {}}])
        first, second = listener('Tell the office'), listener('Tell the kitchen')
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find',
                      (400, {'error': {'code': 'invalid_request', 'message': 'Nope.'}}))
        save = lambda choice: self.client.post(  # noqa: E731
            reverse('workflow_save', args=[failing.pk]),
            json.dumps({'name': 'Cards', 'description': ' Gives cards. ', 'on_failure': choice}),
            content_type='application/json')

        steps = failing.steps
        save(str(second.pk))
        failing.refresh_from_db()
        self.assertEqual((failing.name, failing.description, failing.failures_to), ('Cards', 'Gives cards.', second))
        self.assertEqual(failing.steps, steps)                     # the steps were left alone
        self.deliver(self.th, self.level_event())
        self.assertEqual((first.runs.count(), second.runs.count()), (0, 1))

        save('none')
        self.deliver(self.th, self.level_event(event_id='evt_2'))
        self.assertEqual((first.runs.count(), second.runs.count()), (0, 1))

        save(str(failing.pk))                                       # not a listener: back to everyone
        failing.refresh_from_db()
        self.assertEqual((failing.report_failures, failing.failures_to), (True, None))
        self.deliver(self.th, self.level_event(event_id='evt_3'))
        self.assertEqual((first.runs.count(), second.runs.count()), (1, 2))

        page = self.client.get(reverse('builder', args=[failing.pk])).content.decode()
        self.assertIn('>Tell the kitchen</option>', page)
        self.assertNotIn('None yet', page)
        self.assertIn('Gives cards.</textarea>', page)

    def test_shift_sync_recipe(self):
        workflow = self.recipe('shift-sync')
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.ensure', (200, {'staff_id': '5', 'created': True}))
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/shift.add', (200, {'shift_id': '3', 'status': 'published'}))
        self.deliver(self.th, {'id': 'evt_s', 'type': 'shift.signed_up', 'data': {
            'person': {'name': 'Ana R.', 'email': 'ana@example.org'},
            'shift': {'starts_at': '2026-11-28T09:00:00-08:00', 'ends_at': '2026-11-28T12:00:00-08:00'}}})
        self.assertEqual(workflow.runs.get().status, Run.SUCCEEDED)
        self.assertEqual(self.world.to('https://pv.test/switchboard/v1/actions/shift.add')[0]['json'],
                         {'staff_id': '5', 'starts_at': '2026-11-28T09:00:00-08:00', 'ends_at': '2026-11-28T12:00:00-08:00'})


class BranchTests(Base):
    """If and Switch: one branch runs, then whatever comes after them."""

    find = 'https://pv.test/switchboard/v1/actions/staff.find'
    issue = 'https://pv.test/switchboard/v1/actions/staff_card.issue'
    ensure = 'https://pv.test/switchboard/v1/actions/staff.ensure'

    def card(self, uid, amount):
        return {'uid': uid, 'node': 'action', 'connection': self.pv.id, 'key': 'staff_card.issue',
                'params': {'staff_id': '{{f.staff_id}}', 'amount': amount}}

    def if_workflow(self):
        return Workflow.objects.create(name='Card or sign up', enabled=True, steps=[
            {'uid': 't', 'node': 'event', 'connection': self.th.id, 'key': 'volunteer.level_reached', 'params': {}},
            {'uid': 'f', 'node': 'action', 'connection': self.pv.id, 'key': 'staff.find',
             'params': {'email': '{{t.person.email}}'}},
            {'uid': 'i', 'node': 'if', 'params': {'left': '{{f.found}}', 'op': 'true'}, 'branches': [
                {'id': 'true', 'steps': [self.card('c', '10')]},
                {'id': 'false', 'steps': [
                    {'uid': 'e', 'node': 'action', 'connection': self.pv.id, 'key': 'staff.ensure',
                     'params': {'name': '{{t.person.name}}', 'email': '{{t.person.email}}'}}]},
            ]},
            {'uid': 'after', 'node': 'http', 'params': {'method': 'POST', 'url': 'https://chat.test/send',
                                                         'body': 'Went {{i.branch}} for {{t.person.name}}'}},
        ])

    def test_if_takes_the_true_branch_then_carries_on(self):
        workflow = self.if_workflow()
        self.world.on('POST', self.find, (200, {'found': True, 'staff_id': '12'}))
        self.world.on('POST', self.issue, (200, {'card_id': '7'}))
        self.world.on('POST', 'https://chat.test/send', (200, {'ok': True}))
        self.deliver(self.th, self.level_event())
        run = workflow.runs.get()
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual([s.uid for s in run.step_results.all()], ['t', 'f', 'i', 'c', 'after'])
        self.assertEqual(run.context['i'], {'result': True, 'branch': 'true'})
        self.assertEqual(self.world.to(self.ensure), [])
        self.assertEqual(self.world.to('https://chat.test/send')[0]['raw'], 'Went true for Maria K.')

    def test_if_takes_the_false_branch(self):
        workflow = self.if_workflow()
        self.world.on('POST', self.find, (200, {'found': False}))
        self.world.on('POST', self.ensure, (200, {'staff_id': '30', 'created': True}))
        self.world.on('POST', 'https://chat.test/send', (200, {'ok': True}))
        self.deliver(self.th, self.level_event())
        run = workflow.runs.get()
        self.assertEqual([s.uid for s in run.step_results.all()], ['t', 'f', 'i', 'e', 'after'])
        self.assertEqual(self.world.to(self.issue), [])
        page = self.client.get(reverse('runs'))
        self.assertContains(page, 'Went out of False')
        self.assertContains(page, 'Add staff member')
        self.assertNotContains(page, 'Issue staff card')   # the branch not taken isn't listed

    def test_retry_inside_a_branch_keeps_the_decision_and_repeats_nothing(self):
        workflow = self.if_workflow()
        self.world.on('POST', self.find, (200, {'found': True, 'staff_id': '12'}))
        self.world.on('POST', self.issue, (500, {'error': {'code': 'server_error', 'message': 'Oops.'}}))
        self.world.on('POST', 'https://chat.test/send', (200, {'ok': True}))
        self.deliver(self.th, self.level_event())
        run = workflow.runs.get()
        self.assertEqual((run.status, run.failed_uid), (Run.FAILED, 'c'))
        self.assertContains(self.client.get(reverse('runs')), 'Retry from “Issue staff card”')
        key = self.world.to(self.issue)[0]['headers']['Idempotency-Key']
        # Even if Pavilion would now say "not found", the If already went True.
        self.world.on('POST', self.find, (200, {'found': False}))
        self.world.on('POST', self.issue, (200, {'card_id': '7'}))
        self.client.post(reverse('run_retry', args=[run.pk]))
        run.refresh_from_db()
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual(len(self.world.to(self.find)), 1)
        self.assertEqual(self.world.to(self.issue)[-1]['headers']['Idempotency-Key'], key)
        self.assertEqual([s.uid for s in run.step_results.all()], ['t', 'f', 'i', 'c', 'after'])
        self.assertEqual(self.world.to(self.ensure), [])

    def switch_workflow(self):
        case = lambda cid, op, value, amount, **more: {  # noqa: E731
            'id': cid, 'op': op, 'value': value, 'value2': more.get('value2', ''), 'label': more.get('label', ''),
            'steps': [self.card('k' + cid, amount)]}
        return Workflow.objects.create(name='Card by level', enabled=True, steps=[
            {'uid': 't', 'node': 'event', 'connection': self.th.id, 'key': 'volunteer.level_reached', 'params': {}},
            {'uid': 'f', 'node': 'action', 'connection': self.pv.id, 'key': 'staff.find',
             'params': {'email': '{{t.person.email}}'}},
            {'uid': 's', 'node': 'switch', 'params': {'on': '{{t.level}}'}, 'branches': [
                case('a', 'lte', '2', '5'), case('b', 'eq', '3', '10', label='Level three'),
                case('c', 'between', '4', '15', value2='6'),
                {'id': 'default', 'steps': []},
            ]},
        ])

    def test_switch_takes_the_first_matching_case_or_otherwise(self):
        workflow = self.switch_workflow()
        self.world.on('POST', self.find, (200, {'found': True, 'staff_id': '12'}))
        self.world.on('POST', self.issue, (200, {'card_id': '7'}))
        for level, amount, case in ((1, 5.0, 'is at most 2'), (3, 10.0, 'Level three'), (5, 15.0, 'is between 4 and 6')):
            self.deliver(self.th, self.level_event(level=level, event_id=f'evt_{level}'))
            run = workflow.runs.first()
            self.assertEqual(self.world.to(self.issue)[-1]['json']['amount'], amount)
            self.assertEqual(run.context['s']['case'], case)
        issued = len(self.world.to(self.issue))
        self.deliver(self.th, self.level_event(level=9, event_id='evt_9'))
        run = workflow.runs.first()
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual(run.context['s'], {'matched': False, 'branch': 'default', 'case': 'Otherwise'})
        self.assertEqual(len(self.world.to(self.issue)), issued)

    def test_filter_inside_a_branch_stops_the_whole_run(self):
        workflow = self.if_workflow()
        steps = workflow.steps
        steps[2]['branches'][0]['steps'].insert(0, {'uid': 'g', 'node': 'condition',
                                                    'params': {'left': '{{t.level}}', 'op': 'gte', 'right': '4'}})
        workflow.steps = steps
        workflow.save()
        self.world.on('POST', self.find, (200, {'found': True, 'staff_id': '12'}))
        self.deliver(self.th, self.level_event(level=3))
        run = workflow.runs.get()
        self.assertEqual(run.status, Run.STOPPED)
        self.assertEqual(self.world.to('https://chat.test/send'), [])

    def test_older_trees_are_rewired_into_a_graph(self):
        steps = nodes.upgrade(self.if_workflow().steps)
        wires = {s['uid']: s['next'] for s in steps}
        self.assertEqual(wires, {'t': {'main': 'f'}, 'f': {'main': 'i'}, 'i': {'true': 'c', 'false': 'e'},
                                 'c': {'main': 'after'}, 'e': {'main': 'after'}, 'after': {}})
        self.assertIs(nodes.upgrade(steps), steps)
        self.assertEqual([s['uid'] for s in nodes.before(steps, 'e')], ['t', 'f', 'i'])       # not the other output
        self.assertEqual([s['uid'] for s in nodes.before(steps, 'after')], ['t', 'f', 'i', 'c', 'e'])
        switch = nodes.find(self.switch_workflow().steps, 's')
        self.assertEqual(nodes.ports(switch), ['a', 'b', 'c', 'default'])
        self.assertEqual(switch['next'], {'a': 'ka', 'b': 'kb', 'c': 'kc'})
        self.assertEqual([nodes.port_label(switch, p) for p in nodes.ports(switch)],
                         ['is at most 2', 'Level three', 'is between 4 and 6', 'Otherwise'])

    def test_problems_only_count_steps_wired_to_the_trigger(self):
        connections = {self.th.id: self.th, self.pv.id: self.pv}
        steps = nodes.upgrade(self.if_workflow().steps)
        self.assertEqual(nodes.problems(steps, connections), [])
        nodes.find(steps, 'e')['params']['email'] = ''
        self.assertEqual(nodes.problems(steps, connections), ['"Add staff member" needs email.'])
        nodes.find(steps, 'i')['next'].pop('false')         # unplug it: it can't run, so it can't be wrong
        self.assertEqual(nodes.problems(steps, connections), [])
        steps.append({'uid': 's', 'node': 'switch', 'params': {'on': '{{t.level}}'}, 'cases': nodes.new_cases(), 'next': {}})
        nodes.find(steps, 'after')['next'] = {'main': 's'}
        self.assertEqual(nodes.problems(steps, connections), ['A Switch case has nothing to compare with.'])

    def test_an_unconnected_output_just_ends_the_run(self):
        workflow = self.if_workflow()
        steps = nodes.upgrade(workflow.steps)
        nodes.find(steps, 'i')['next'].pop('false')
        workflow.steps = steps
        workflow.save()
        self.world.on('POST', self.find, (200, {'found': False}))
        self.deliver(self.th, self.level_event())
        run = workflow.runs.get()
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual([s.uid for s in run.step_results.all()], ['t', 'f', 'i'])


class BranchBuilderTests(Base):
    def post(self, name, workflow, body):
        return self.client.post(reverse(f'workflow_{name}', args=[workflow.pk]), json.dumps(body),
                                content_type='application/json')

    def test_save_keeps_wiring_and_cleans_it(self):
        workflow = Workflow.objects.create(name='New')
        http = lambda uid, **more: {'uid': uid, 'node': 'http', 'params': {'url': 'https://a.test'}, 'next': {}, **more}  # noqa: E731
        steps = [
            http('h1', x=120.6, y='40', next={'main': 't'}),                       # a wire into the trigger
            {'uid': 't', 'node': 'manual', 'params': {}, 'next': {'main': 'i', 'bogus': 'h1'}},
            {'uid': 'i', 'node': 'if', 'params': {'left': '{{t.started_by}}', 'op': 'eq', 'right': 'andrew'},
             'next': {'true': 'h1', 'false': 's', 'main': 'h2'}},
            {'uid': 's', 'node': 'switch', 'params': {'on': '{{t.started_by}}'}, 'x': 'far', 'next': {
                'c1': 'h2', 'c1b': 'h2', 'default': 'i', 'ghost': 'h2'}, 'cases': [
                {'id': 'c1', 'op': 'nonsense', 'value': 'andrew'}, {'id': 'c1', 'op': 'eq', 'value': 'again'},
                {'id': 'default', 'value': 'x'}, {'id': 'c1b', 'op': 'between', 'value': '1', 'value2': '2'}]},
            http('h2', next={'main': 'h2'}),                                        # a wire to itself
            http('t'), {'uid': 'x', 'node': 'evil', 'next': {}},
        ]
        answer = self.post('save', workflow, {'steps': steps}).json()
        self.assertEqual(answer['problems'], [])
        workflow.refresh_from_db()
        by_uid = {s['uid']: s for s in workflow.steps}
        self.assertEqual([s['uid'] for s in workflow.steps], ['t', 'h1', 'i', 's', 'h2'])   # trigger first
        self.assertEqual(by_uid['t']['next'], {'main': 'i'})
        self.assertEqual(by_uid['h1'], {**by_uid['h1'], 'x': 121, 'y': 40, 'next': {}})
        self.assertEqual(by_uid['i']['next'], {'true': 'h1', 'false': 's'})
        self.assertEqual([c['id'] for c in by_uid['s']['cases']], ['c1', 'c1b'])
        self.assertEqual(by_uid['s']['cases'][0]['op'], 'eq')
        self.assertEqual(by_uid['s']['next'], {'c1': 'h2', 'c1b': 'h2'})         # the loop back to the If is gone
        self.assertEqual((by_uid['s']['x'], by_uid['h2']['next']), (None, {}))
        page = self.client.get(reverse('builder', args=[workflow.pk]))
        self.assertEqual([d['title'] for d in page.context['data']['catalog']['steps']['basics']],
                         ['Filter', 'If', 'Switch', 'For each', 'Stop with an error', 'Set fields',
                          'Convert to a number', 'Convert to a whole number', 'Convert to text', 'Convert to yes or no',
                          'Calculate', 'Change text', 'Change a date', 'Format a date', 'Time between dates',
                          'Send an HTTP request'])
        self.assertContains(self.client.get(reverse('workflows')), '5 steps')

    def test_older_tree_workflows_still_open_and_save(self):
        workflow = Workflow.objects.create(name='Old', steps=[
            {'uid': 't', 'node': 'manual', 'params': {}},
            {'uid': 'i', 'node': 'if', 'params': {'left': 'x', 'op': 'not_empty'}, 'branches': [
                {'id': 'true', 'steps': [{'uid': 'h', 'node': 'http', 'params': {'url': 'https://a.test'}}]},
                {'id': 'false', 'steps': 'not a list'}]},
        ])
        sent = self.client.get(reverse('builder', args=[workflow.pk])).context['data']['workflow']['steps']
        self.assertEqual([(s['uid'], s['next']) for s in sent], [('t', {'main': 'i'}), ('i', {'true': 'h'}), ('h', {})])
        self.post('save', workflow, {'steps': workflow.steps})
        workflow.refresh_from_db()
        self.assertEqual(workflow.steps[1]['next'], {'true': 'h'})
        self.assertNotIn('branches', workflow.steps[1])

    def test_test_step_on_an_if_and_inside_a_branch(self):
        workflow = Workflow.objects.create(name='New')
        steps = [
            {'uid': 't', 'node': 'manual', 'params': {}},
            {'uid': 'i', 'node': 'if', 'params': {'left': '{{t.started_by}}', 'op': 'eq', 'right': 'nobody'},
             'branches': [{'id': 'true', 'steps': []}, {'id': 'false', 'steps': [
                 {'uid': 'h', 'node': 'http', 'params': {'method': 'POST', 'url': 'https://chat.test/send',
                                                          'body': '{{i.branch}} {{t.started_by}}'}}]}]},
        ]
        answer = self.post('test_step', workflow, {'steps': steps, 'uid': 'i'}).json()
        self.assertEqual((answer['output'], answer['took']), ({'result': False, 'branch': 'false'}, 'False'))
        self.world.on('POST', 'https://chat.test/send', (200, {'ok': True}))
        self.post('test_step', workflow, {'steps': steps, 'uid': 'h'})
        self.assertEqual(self.world.calls[-1]['raw'], 'false Andrew')
        whole = self.post('test', workflow, {'steps': steps}).json()
        self.assertEqual([(s['uid'], s['status']) for s in whole['steps']], [('t', 'ok'), ('i', 'ok'), ('h', 'ok')])


class ContractTests(Base):
    """Buildings are held to their manifest (board/schema.py)."""

    find = 'https://pv.test/switchboard/v1/actions/staff.find'
    issue = 'https://pv.test/switchboard/v1/actions/staff_card.issue'

    def card_workflow(self, **params):
        return Workflow.objects.create(name='Card', enabled=True, steps=[
            {'uid': 't', 'node': 'event', 'connection': self.th.id, 'key': 'volunteer.level_reached', 'params': {}},
            {'uid': 'c', 'node': 'action', 'connection': self.pv.id, 'key': 'staff_card.issue',
             'params': {'staff_id': '12', 'amount': '10', **params}},
        ])

    def test_a_manifest_switchboard_cannot_use_is_refused_with_the_reason(self):
        from . import schema
        broken = json.loads(json.dumps(PV_MANIFEST))
        broken['actions'][0]['kind'] = 'query'
        broken['actions'][2]['params'][1]['type'] = 'dollars'
        broken['triggers'] = [{'type': 'Order Placed', 'fields': []}]
        errors, _notes = schema.manifest_problems(broken)
        self.assertEqual(errors, [
            'event "Order Placed": the type should be lowercase words joined by dots, like "shift.signed_up"',
            'action "staff.find": "kind" should be "lookup" or "action"',
            'action "staff_card.issue": the param "amount" has no type Switchboard knows (one of string, int, number, bool, datetime, money)',
        ])
        Connection.objects.all().delete()
        self.world.on('GET', 'https://pv.test/.well-known/switchboard', (200, broken))
        page = self.client.post(reverse('building_connect'), {'address': 'pv.test'}, follow=True)
        self.assertContains(page, 'describes itself in a way Switchboard can&#x27;t use')
        self.assertContains(page, '(and 2 more)')
        self.assertEqual(Connection.objects.count(), 0)

    def test_small_slips_in_a_manifest_are_kept_as_notes_not_refused(self):
        sloppy = json.loads(json.dumps(PV_MANIFEST))
        sloppy['actions'][2]['output'][1]['example'] = '10.00'           # a money example given as text
        del sloppy['actions'][0]['output'][1]['example']
        Connection.objects.all().delete()
        self.world.on('GET', 'https://pv.test/.well-known/switchboard', (200, sloppy))
        self.client.post(reverse('building_connect'), {'address': 'pv.test'})
        connection = Connection.objects.get()
        self.assertEqual(connection.contract_notes, [
            'action "staff.find": the field "staff_id" has no example',
            'action "staff_card.issue": the example for "amount" should be a number',
        ])
        Connection.objects.update(status=Connection.CONNECTED)
        self.assertContains(self.client.get(reverse('buildings')), '2 things that don&#x27;t match what Pavilion says about itself')

    def test_settings_outside_a_params_limits_never_leave_switchboard(self):
        workflow = self.card_workflow(label='Meal card for {{t.person.name}} of the cathedral kitchen')
        self.deliver(self.th, self.level_event())
        self.assertEqual(workflow.runs.get().error, 'Card label can be at most 30 characters (this is 47).')
        self.assertEqual(self.world.to(self.issue), [])
        workflow.steps[1]['params'].update(label='Meal card', amount='{{t.level}}00000')
        workflow.save()
        self.deliver(self.th, self.level_event(event_id='evt_2'))
        self.assertEqual(workflow.runs.first().error, 'Amount should be at most 9999.99.')
        self.assertEqual(self.world.to(self.issue), [])

    def test_typed_in_settings_are_checked_before_the_workflow_can_be_switched_on(self):
        connections = {self.th.id: self.th, self.pv.id: self.pv}
        problems = lambda **params: nodes.problems(self.card_workflow(**params).steps, connections)  # noqa: E731
        self.assertEqual(problems(label='Volunteer meal card'), [])
        self.assertEqual(problems(label='A label that is much too long to be a card type name'),
                         ['"Issue staff card": card label can be at most 30 characters (this is 52).'])
        self.assertEqual(problems(amount='ten'), ['"Issue staff card": amount "ten" is not a number.'])
        self.assertEqual(problems(amount='0'), ['"Issue staff card": amount should be at least 0.01.'])
        self.assertEqual(problems(amount='{{t.level}}'), [])              # a field: checked when it runs
        page = self.client.get(reverse('builder', args=[self.card_workflow().pk]))
        helps = {p['key']: p['help'] for p in page.context['data']['defs'][f'action:{self.pv.pk}:staff_card.issue']['params']}
        self.assertEqual((helps['label'], helps['amount']), ('At most 30 characters.', 'Between 0.01 and 9999.99.'))

    def test_an_answer_that_breaks_the_manifest_is_noted_but_the_run_goes_on(self):
        workflow = self.card_workflow()
        self.world.on('POST', self.issue, (200, {'card_id': 7, 'amount': '10.00'}))
        self.deliver(self.th, self.level_event())
        self.assertEqual(workflow.runs.get().status, Run.SUCCEEDED)
        self.pv.refresh_from_db()
        self.assertEqual(self.pv.contract_notes, [
            '"Issue staff card" answered differently from its manifest: "card_id" should be text, but was 7',
            '"Issue staff card" answered differently from its manifest: "amount" should be a number, but was \'10.00\'',
        ])
        self.deliver(self.th, self.level_event(event_id='evt_2'))
        self.pv.refresh_from_db()
        self.assertEqual(len(self.pv.contract_notes), 2)                   # the same note isn't kept twice

    def test_events_are_checked_against_the_manifest_too(self):
        event = self.level_event()
        event['data']['level'] = 'three'
        self.deliver(self.th, event)
        self.deliver(self.th, {'id': 'evt_x', 'type': 'volunteer.vanished', 'data': {}})
        self.th.refresh_from_db()
        self.assertEqual(self.th.contract_notes, [
            'The event "volunteer.level_reached" came differently from its manifest: "level" should be a whole number, but was \'three\'',
            'It sent an event its manifest does not list: "volunteer.vanished"',
        ])
        self.world.on('GET', 'https://th.test/.well-known/switchboard', (200, TH_MANIFEST))
        self.world.on('GET', 'https://th.test/switchboard/v1/', (200, {'ok': True}))
        self.client.post(reverse('building_refresh', args=[self.th.pk]))
        self.th.refresh_from_db()
        self.assertEqual(self.th.contract_notes, [])                        # checking again starts clean

    def test_value_types(self):
        from .schema import type_error
        for value, kind in (('x', 'string'), (3, 'int'), (3, 'number'), (2.5, 'money'), (False, 'bool'),
                            ('2026-11-19T16:20:04-08:00', 'datetime'), ('2026-11-19T16:20:04Z', 'datetime')):
            self.assertEqual(type_error(value, kind), '', (value, kind))
        for value, kind in ((3, 'string'), (True, 'int'), (2.5, 'int'), ('3', 'number'), (1, 'bool'), ('tomorrow', 'datetime')):
            self.assertNotEqual(type_error(value, kind), '', (value, kind))


class OptionsTests(Base):
    """A param can offer a list the building serves live (PROTOCOL.md: "Options from the building")."""

    url = 'https://pv.test/switchboard/v1/options/roles'

    def setUp(self):
        super().setUp()
        manifest = json.loads(json.dumps(PV_MANIFEST))
        manifest['actions'][1]['params'].append({'key': 'role', 'type': 'string', 'label': 'Role', 'options': 'roles'})
        buildings.apply_manifest(self.pv, manifest)
        self.pv.save()
        self.workflow = Workflow.objects.create(name='Invite', steps=[
            {'uid': 't', 'node': 'manual', 'params': {}, 'next': {'main': 'a'}},
            {'uid': 'a', 'node': 'action', 'connection': self.pv.id, 'key': 'staff.ensure', 'params': {}, 'next': {}}])

    def ask(self, **body):
        body = {'connection': self.pv.id, 'name': 'roles', **body}
        return self.client.post(reverse('workflow_options', args=[self.workflow.pk]), json.dumps(body),
                                content_type='application/json').json()

    def test_the_param_says_where_its_list_comes_from(self):
        role = nodes.describe(self.workflow.steps[1], {self.pv.id: self.pv})['params'][-1]
        self.assertEqual((role['type'], role['options']), ('string', 'roles'))
        self.assertEqual(nodes.describe(self.workflow.steps[1], {self.pv.id: self.pv})['building'], 'Pavilion')
        page = self.client.get(reverse('builder', args=[self.workflow.pk]))
        self.assertContains(page, reverse('workflow_options', args=[self.workflow.pk]))

    def test_the_list_is_read_from_the_building_each_time(self):
        self.world.on('GET', self.url, (200, {'options': [{'value': 'Cook', 'label': 'Cook'}, {'value': 'Barista'},
                                                          {'value': 'Cook', 'label': 'again'}, {'value': ''}, {'label': 'no value'},
                                                          {'value': {'x': 1}}, {'value': 12, 'label': 'By id'}]}),
                      (200, {'options': [{'value': 'Cook', 'label': 'Cook'}, {'value': 'First aid', 'label': 'First aid'}]}))
        self.assertEqual(self.ask(), {'ok': True, 'options': [{'value': 'Cook', 'label': 'Cook'}, {'value': 'Barista', 'label': 'Barista'},
                                                              {'value': 12, 'label': 'By id'}]})
        self.assertEqual([o['value'] for o in self.ask()['options']], ['Cook', 'First aid'])   # a role added since
        call = self.world.to(self.url)[0]
        self.assertEqual((call['method'], call['headers']['Authorization']), ('GET', 'Bearer sbk_test'))

    def test_what_goes_wrong_is_said_plainly(self):
        self.world.on('GET', self.url, (404, {'error': {'code': 'unknown_options', 'message': 'Pavilion has no list called roles.'}}))
        self.assertEqual(self.ask(), {'error': 'Pavilion has no list called roles.'})
        self.assertIn("can't ask for", self.ask(name='../secrets')['error'])
        self.world.on('GET', self.url, (401, {}))
        self.assertIn('no longer accepts our key', self.ask()['error'])
        self.pv.refresh_from_db()
        self.assertEqual(self.pv.status, Connection.BROKEN)
        self.assertIn('not connected', self.ask()['error'])
        self.assertEqual(self.ask(connection=999)['error'], 'That building is no longer connected.')

    def test_a_manifest_naming_a_list_badly_is_noted(self):
        from . import schema
        manifest = json.loads(json.dumps(PV_MANIFEST))
        manifest['actions'][1]['params'].append({'key': 'role', 'type': 'string', 'label': 'Role', 'options': 'Roles!'})
        errors, notes = schema.manifest_problems(manifest)
        self.assertEqual(errors, [])
        self.assertIn('action "staff.ensure": "options" on "role" should name a list, like "roles"', notes)


class LoopTests(Base):
    """For each: the "Each item" path runs once per item, then "When done"."""

    issue = 'https://pv.test/switchboard/v1/actions/staff_card.issue'
    people = [{'id': '11', 'name': 'Ana', 'level': 1}, {'id': '12', 'name': 'Bo', 'level': 3}, {'id': '13', 'name': 'Cy', 'level': 5}]

    def workflow(self, body=None, source='{{t.body.people}}'):
        body = body or [{'uid': 'c', 'node': 'action', 'connection': self.pv.id, 'key': 'staff_card.issue', 'next': {},
                         'params': {'staff_id': '{{l.item.id}}', 'amount': '{{l.index}}', 'label': '{{l.item.name}} of {{l.count}}'}}]
        return Workflow.objects.create(name='Cards for all', enabled=True, steps=[
            {'uid': 't', 'node': 'webhook', 'params': {}, 'next': {'main': 'l'}},
            {'uid': 'l', 'node': 'loop', 'params': {'list': source}, 'next': {'each': body[0]['uid'], 'done': 'd'}},
            *body,
            {'uid': 'd', 'node': 'http', 'next': {}, 'params': {'method': 'POST', 'url': 'https://chat.test/send',
                                                                 'body': 'Done {{l.count}}, last was {{l.item.name}}'}},
        ])

    def call(self, workflow, body):
        self.client.post(reverse('workflow_hook', args=[workflow.hook_token]), json.dumps(body), content_type='application/json')
        return workflow.runs.first()

    def setUp(self):
        super().setUp()
        self.world.on('POST', self.issue, (200, {'card_id': '7'}))
        self.world.on('POST', 'https://chat.test/send', (200, {'ok': True}))

    def test_each_item_gets_its_turn_then_the_workflow_carries_on(self):
        run = self.call(self.workflow(), {'people': self.people})
        self.assertEqual(run.status, Run.SUCCEEDED)
        sent = [c['json'] for c in self.world.to(self.issue)]
        self.assertEqual(sent, [{'staff_id': '11', 'amount': 1.0, 'label': 'Ana of 3'},
                                {'staff_id': '12', 'amount': 2.0, 'label': 'Bo of 3'},
                                {'staff_id': '13', 'amount': 3.0, 'label': 'Cy of 3'}])
        keys = [c['headers']['Idempotency-Key'] for c in self.world.to(self.issue)]
        self.assertEqual(len(set(keys)), 3)                                   # one per item, so none is "a repeat"
        self.assertEqual(self.world.to('https://chat.test/send')[0]['raw'], 'Done 3, last was Cy')
        self.assertEqual([(r.uid, r.iteration) for r in run.step_results.all()],
                         [('t', ''), ('l', ''), ('c', '1'), ('c', '2'), ('c', '3'), ('d', '')])
        self.assertEqual(run.step_results.get(uid='l').output, {'count': 3})
        page = self.client.get(reverse('runs'))
        self.assertContains(page, 'item 2')
        self.assertContains(page, '3 items')

    def test_a_filter_inside_the_loop_skips_only_that_item(self):
        check = {'uid': 'f', 'node': 'condition', 'params': {'left': '{{l.item.level}}', 'op': 'gte', 'right': '3'}, 'next': {'main': 'c'}}
        card = {'uid': 'c', 'node': 'action', 'connection': self.pv.id, 'key': 'staff_card.issue', 'next': {},
                'params': {'staff_id': '{{l.item.id}}', 'amount': '10'}}
        run = self.call(self.workflow([check, card]), {'people': self.people})
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual([c['json']['staff_id'] for c in self.world.to(self.issue)], ['12', '13'])
        skipped = run.step_results.get(uid='f', iteration='1')
        self.assertEqual((skipped.status, skipped.note), ('stopped', "Check didn't pass, so this item was skipped"))
        self.assertEqual(len(self.world.to('https://chat.test/send')), 1)        # "When done" still ran

    def test_retry_picks_up_at_the_item_that_failed(self):
        workflow = self.workflow()
        self.world.on('POST', self.issue, (200, {'card_id': '1'}), (422, {'error': {'code': 'invalid_params', 'message': 'No such staff.'}}))
        run = self.call(workflow, {'people': self.people})
        self.assertEqual((run.status, run.failed_uid, run.error), (Run.FAILED, 'c', '422 · No such staff.'))
        self.assertEqual(len(self.world.to(self.issue)), 2)
        second_key = self.world.to(self.issue)[1]['headers']['Idempotency-Key']
        self.world.on('POST', self.issue, (200, {'card_id': '2'}))
        self.client.post(reverse('run_retry', args=[run.pk]))
        run.refresh_from_db()
        self.assertEqual(run.status, Run.SUCCEEDED)
        calls = self.world.to(self.issue)
        self.assertEqual([c['json']['staff_id'] for c in calls], ['11', '12', '12', '13'])      # Ana wasn't done again
        self.assertEqual(calls[2]['headers']['Idempotency-Key'], second_key)
        self.assertEqual([(r.uid, r.iteration, r.status) for r in run.step_results.all()],
                         [('t', '', 'ok'), ('l', '', 'ok'), ('c', '1', 'ok'), ('c', '2', 'ok'), ('c', '3', 'ok'), ('d', '', 'ok')])

    def test_text_with_commas_an_empty_list_and_things_that_are_not_lists(self):
        note = [{'uid': 'h', 'node': 'http', 'next': {}, 'params': {'method': 'POST', 'url': 'https://chat.test/item', 'body': '{{l.item}}'}}]
        self.world.on('POST', 'https://chat.test/item', (200, {'ok': True}))
        self.call(self.workflow(note, '{{t.body.names}}'), {'names': 'Ana, Bo,\nCy,'})
        self.assertEqual([c['raw'] for c in self.world.to('https://chat.test/item')], ['Ana', 'Bo', 'Cy'])

        run = self.call(self.workflow(), {'people': []})
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual(self.world.to('https://chat.test/send')[-1]['raw'], 'Done 0, last was ')

        run = self.call(self.workflow(source='{{t.body.count}}'), {'count': 3})
        self.assertEqual((run.status, run.error), (Run.FAILED, 'List to go through: "3" isn\'t a list.'))
        run = self.call(self.workflow(source='{{t.body.nothing}}'), {})
        self.assertEqual(run.error, 'List to go through is empty. Check where this step gets it from.')
        with self.settings(LOOP_LIMIT=2):
            run = self.call(self.workflow(), {'people': self.people})
        self.assertEqual(run.error, 'This list has 3 items. A For each goes through at most 2.')

    def test_a_loop_inside_a_loop(self):
        inner = [
            {'uid': 'm', 'node': 'loop', 'params': {'list': '{{l.item.shifts}}'}, 'next': {'each': 'h'}},
            {'uid': 'h', 'node': 'http', 'next': {}, 'params': {'method': 'POST', 'url': 'https://chat.test/item',
                                                                 'body': '{{l.item.name}} {{m.item.day}} ({{l.index}}.{{m.index}})'}},
        ]
        self.world.on('POST', 'https://chat.test/item', (200, {'ok': True}))
        run = self.call(self.workflow(inner), {'people': [
            {'name': 'Ana', 'shifts': [{'day': 'Mon'}, {'day': 'Tue'}]}, {'name': 'Bo', 'shifts': [{'day': 'Wed'}]}]})
        self.assertEqual([c['raw'] for c in self.world.to('https://chat.test/item')], ['Ana Mon (1.1)', 'Ana Tue (1.2)', 'Bo Wed (2.1)'])
        self.assertEqual(list(run.step_results.filter(uid='h').values_list('iteration', flat=True)), ['1.1', '1.2', '2.1'])
        self.assertEqual(len({k for k in run.context if k.startswith('h@')}), 3)

    def test_a_step_cannot_be_both_inside_the_loop_and_after_it(self):
        workflow = self.workflow()
        steps = workflow.steps
        steps[2]['next'] = {'main': 'd'}        # the card step leads on into the "When done" step
        connections = {self.th.id: self.th, self.pv.id: self.pv}
        self.assertEqual(nodes.problems(steps, connections), [
            '"Send an HTTP request" is wired both inside a For each and after it. Give the loop\'s two outputs their own steps.'])
        self.assertEqual([s['uid'] for s in nodes.before(steps, 'c')], ['t', 'l'])
        self.assertEqual(nodes.port_label(steps[1], 'each'), 'Each item')

    def test_testing_the_loop_and_a_step_inside_it_in_the_builder(self):
        workflow = self.workflow()
        post = lambda name, body: self.client.post(reverse(f'workflow_{name}', args=[workflow.pk]), json.dumps(body),  # noqa: E731
                                                   content_type='application/json').json()
        Workflow.objects.filter(pk=workflow.pk).update(samples={'t': {'body': {'people': self.people}}})
        answer = post('test_step', {'steps': workflow.steps, 'uid': 'l'})
        self.assertEqual(answer['output'], {'item': self.people[0], 'index': 1, 'count': 3})
        self.assertEqual(answer['note'], '3 items to go through')
        post('test_step', {'steps': workflow.steps, 'uid': 'c'})
        self.assertEqual(self.world.to(self.issue)[-1]['json'], {'staff_id': '11', 'amount': 1.0, 'label': 'Ana of 3'})
        whole = post('test', {'steps': workflow.steps})
        self.assertEqual([(s['uid'], s['status']) for s in whole['steps']], [('t', 'ok'), ('l', 'ok'), ('c', 'ok'), ('d', 'ok')])
        workflow.refresh_from_db()
        self.assertEqual(workflow.samples['l'], {'item': self.people[0], 'index': 1, 'count': 3})
        self.assertEqual(workflow.samples['c'], {'card_id': '7'})

    def test_lists_in_a_manifest_are_checked(self):
        from . import schema
        people = {'key': 'people', 'type': 'list', 'items': [{'key': 'name', 'type': 'string', 'example': 'Ana'},
                                                              {'key': 'level', 'type': 'int', 'example': 3}],
                  'example': [{'name': 'Ana', 'level': 3}]}
        good = {'actions': [{'name': 'person.search', 'kind': 'lookup', 'title': 'Search', 'params': [], 'output': [people]}]}
        self.assertEqual(schema.manifest_problems(good), ([], []))
        self.assertEqual(schema.mismatches([people], {'people': [{'name': 'Ana', 'level': 3}, {'name': 'Bo', 'level': 'two'}]}),
                         ['"people" item 2: "level" should be a whole number, but was \'two\''])
        self.assertEqual(schema.mismatches([people], {'people': 'Ana, Bo'}), ['"people" should be a list of objects, but was \'Ana, Bo\''])
        bad = json.loads(json.dumps(good))
        bad['actions'][0]['output'][0]['items'][0] = {'key': 'tags', 'type': 'list', 'items': [], 'example': []}
        bad['actions'][0]['output'].append({'key': 'rows', 'type': 'list', 'example': []})
        bad['actions'][0]['params'] = [{'key': 'ids', 'type': 'list', 'label': 'Ids'}]
        self.assertEqual(schema.manifest_problems(bad)[0], [
            'action "person.search": the param "ids" has no type Switchboard knows (one of string, int, number, bool, datetime, money)',
            'action "person.search", list "people": the list "tags" is inside another list',
            'action "person.search": the list "rows" does not say what its items hold'])
        connection = connect({**PV_MANIFEST, 'actions': good['actions']}, 'lists.test')
        definition = nodes.describe({'uid': 'x', 'node': 'action', 'connection': connection.id, 'key': 'person.search'},
                                    {connection.id: connection})
        self.assertEqual([f['key'] for f in definition['out'][0]['items']], ['name', 'level'])


class RunawayTests(Base):
    def test_a_workflow_that_keeps_starting_itself_is_switched_off(self):
        workflow = self.recipe()
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find', (200, {'found': False}))
        with self.settings(RUNAWAY_LIMIT=3):
            for n in range(5):
                self.deliver(self.th, self.level_event(event_id=f'evt_{n}'))
        workflow.refresh_from_db()
        self.assertFalse(workflow.enabled)
        self.assertEqual([r.status for r in workflow.runs.order_by('id')], ['stopped'] * 3 + ['failed'])
        self.assertIn('looks like a loop', workflow.runs.first().error)
        self.assertEqual(engine.missed_events(workflow).count(), 1)     # the one after it was paused can be replayed
        self.assertContains(self.client.get(reverse('runs')), 'looks like a loop')


class HookTests(Base):
    def test_bad_signature_and_unknown_connection(self):
        self.recipe()
        self.assertEqual(self.deliver(self.th, self.level_event(), secret='wrong').status_code, 401)
        gone = self.client.post(reverse('building_hook', args=['nope']), b'{}', content_type='application/json')
        self.assertEqual(gone.status_code, 410)
        self.assertEqual(Run.objects.count(), 0)

    def test_paused_workflow_keeps_missed_calls_for_replay(self):
        workflow = self.recipe(enabled=False)
        workflow.paused_at = timezone.now() - datetime.timedelta(minutes=5)
        workflow.save()
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find', (200, {'found': False}))
        self.deliver(self.th, self.level_event())
        self.assertEqual(workflow.runs.count(), 0)
        self.assertEqual(engine.missed_events(workflow).count(), 1)
        page = self.client.get(reverse('builder', args=[workflow.pk]))
        self.assertContains(page, '1 call came in while this was paused')
        self.client.post(reverse('workflow_replay', args=[workflow.pk]))
        workflow.refresh_from_db()
        self.assertTrue(workflow.enabled)
        self.assertEqual(workflow.runs.get().status, Run.STOPPED)
        self.assertEqual(engine.missed_events(workflow).count(), 0)

    def test_filter_is_one_of(self):
        workflow = Workflow.objects.create(name='Some modules', enabled=True, steps=[
            {'uid': 't', 'node': 'webhook', 'params': {}},
            {'uid': 'c', 'node': 'condition', 'params': {'left': '{{t.body.module}}', 'op': 'in', 'right': '4, 6'}},
        ])
        self.client.logout()
        url = reverse('workflow_hook', args=[workflow.hook_token])
        self.client.post(url, json.dumps({'module': 6}), content_type='application/json')
        self.assertEqual(workflow.runs.first().status, Run.SUCCEEDED)
        self.client.post(url, json.dumps({'module': '5'}), content_type='application/json')
        self.assertEqual(workflow.runs.first().status, Run.STOPPED)

    def test_a_duplicated_step_saves_beside_the_original(self):
        switch = {'uid': 's', 'node': 'switch', 'params': {'on': '{{t.body.module}}'}, 'x': 0, 'y': 200,
                  'cases': [{'id': 'c1', 'op': 'in', 'value': '4, 6', 'value2': '', 'label': ''}], 'next': {}}
        copy = dict(json.loads(json.dumps(switch)), uid='s2', x=400)    # what the builder's Duplicate makes
        workflow = Workflow.objects.create(name='Copies', steps=[])
        steps = [{'uid': 't', 'node': 'webhook', 'params': {}, 'next': {'main': 's'}, 'x': 0, 'y': 0}, switch, copy]
        response = self.client.post(reverse('workflow_save', args=[workflow.pk]),
                                    json.dumps({'name': 'Copies', 'steps': steps}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        workflow.refresh_from_db()
        self.assertEqual([s['uid'] for s in workflow.steps], ['t', 's', 's2'])
        self.assertEqual(workflow.steps[2]['cases'][0]['value'], '4, 6')
        self.assertEqual(workflow.steps[2]['next'], {})

    def test_webhook_trigger(self):
        workflow = Workflow.objects.create(name='Intake', enabled=True, steps=[
            {'uid': 't', 'node': 'webhook', 'params': {}},
            {'uid': 'c', 'node': 'condition', 'params': {'left': '{{t.body.email}}', 'op': 'not_empty'}},
        ])
        self.client.logout()
        url = reverse('workflow_hook', args=[workflow.hook_token])
        response = self.client.post(url, json.dumps({'email': 'sam@example.org'}), content_type='application/json')
        self.assertEqual(response.status_code, 202)
        self.assertEqual(workflow.runs.get().status, Run.SUCCEEDED)
        self.client.post(url, '{}', content_type='application/json')
        self.assertEqual(workflow.runs.first().status, Run.STOPPED)
        Workflow.objects.filter(pk=workflow.pk).update(enabled=False)
        self.assertEqual(self.client.post(url, '{}', content_type='application/json').status_code, 409)
        self.assertEqual(self.client.post(reverse('workflow_hook', args=['nope'])).status_code, 404)


class ScheduleTests(Base):
    zone = zoneinfo.ZoneInfo('America/Vancouver')

    def at(self, *parts):
        return datetime.datetime(*parts, tzinfo=self.zone)

    def test_next_fire(self):
        monday_noon = self.at(2026, 11, 23, 12, 0)
        self.assertEqual(worker.next_fire({'repeat': 'week', 'weekday': 'mon', 'time': '08:00'}, monday_noon, self.zone),
                         self.at(2026, 11, 30, 8, 0))
        self.assertEqual(worker.next_fire({'repeat': 'week', 'weekday': 'wed', 'time': '08:00'}, monday_noon, self.zone),
                         self.at(2026, 11, 25, 8, 0))
        self.assertEqual(worker.next_fire({'repeat': 'day', 'time': '18:30'}, monday_noon, self.zone),
                         self.at(2026, 11, 23, 18, 30))
        self.assertEqual(worker.next_fire({'repeat': 'hour', 'time': '00:15'}, monday_noon, self.zone),
                         self.at(2026, 11, 23, 12, 15))

    def test_due_schedule_fires_once_and_moves_on(self):
        Settings.objects.update_or_create(pk=1, defaults={'time_zone': 'America/Vancouver'})
        workflow = Workflow.objects.create(name='Digest', enabled=True, steps=[
            {'uid': 't', 'node': 'schedule', 'params': {'repeat': 'day', 'time': '08:00'}},
            {'uid': 'c', 'node': 'condition', 'params': {'left': '{{t.fired_at}}', 'op': 'not_empty'}},
        ])
        worker.plan(workflow, now=self.at(2026, 11, 23, 7, 0))
        workflow.save()
        self.assertEqual(worker.fire_schedules(now=self.at(2026, 11, 23, 7, 59)), [])
        self.assertEqual(len(worker.fire_schedules(now=self.at(2026, 11, 23, 8, 0, 30))), 1)
        self.assertEqual(worker.fire_schedules(now=self.at(2026, 11, 23, 8, 1)), [])
        run = workflow.runs.get()
        self.assertEqual((run.status, run.trigger_label), (Run.SUCCEEDED, 'Schedule · Every day at 08:00'))
        workflow.refresh_from_db()
        self.assertEqual(workflow.next_fire_at, self.at(2026, 11, 24, 8, 0))

    def test_prune(self):
        workflow = self.recipe()
        old = timezone.now() - datetime.timedelta(days=40)
        Run.objects.create(workflow=workflow, status=Run.SUCCEEDED, created_at=old)
        Run.objects.create(workflow=workflow, status=Run.SUCCEEDED)
        Event.objects.create(connection=self.th, event_id='old', type='x', received_at=old)
        worker._last_prune = None
        worker.prune()
        self.assertEqual((Run.objects.count(), Event.objects.count()), (1, 0))


class ConnectTests(Base):
    def setUp(self):
        super().setUp()
        Connection.objects.all().delete()
        Settings.objects.update_or_create(pk=1, defaults={'org_name': 'Cathedral'})

    def test_handshake(self):
        self.world.on('GET', 'https://pv.test/.well-known/switchboard', (200, PV_MANIFEST))
        response = self.client.post(reverse('building_connect'), {'address': 'pv.test/admin/'})
        connection = Connection.objects.get()
        self.assertEqual(connection.status, Connection.PENDING)
        self.assertTrue(response['Location'].startswith('https://pv.test/switchboard/authorize?callback=http%3A%2F%2Ftestserver%2Fbuildings%2Fcallback%2F&state='))
        self.assertIn('name=Cathedral', response['Location'])

        self.world.on('POST', 'https://pv.test/switchboard/v1/token',
                      (200, {'api_key': 'sbk_live', 'webhook_secret': 'whs', 'connection_id': '7', 'instance': 'Café'}))
        back = self.client.get(reverse('building_callback'), {'state': connection.state, 'code': 'c0de'})
        self.assertRedirects(back, reverse('buildings'))
        connection.refresh_from_db()
        self.assertEqual((connection.status, connection.api_key, connection.webhook_secret), ('connected', 'sbk_live', 'whs'))
        self.assertNotIn('sbk_live', connection.api_key_enc)
        sent = self.world.to('https://pv.test/switchboard/v1/token')[0]['json']
        self.assertEqual(sent['code'], 'c0de')
        self.assertEqual(sent['webhook_url'], f'http://testserver/hooks/building/{connection.hook_token}')
        self.assertContains(self.client.get(reverse('buildings')), 'Pavilion')

    def test_cancel_and_bad_code_leave_nothing_behind(self):
        self.world.on('GET', 'https://pv.test/.well-known/switchboard', (200, PV_MANIFEST))
        self.client.post(reverse('building_connect'), {'address': 'https://pv.test'})
        state = Connection.objects.get().state
        self.client.get(reverse('building_callback'), {'state': state, 'error': 'access_denied'})
        self.assertEqual(Connection.objects.count(), 0)

        self.client.post(reverse('building_connect'), {'address': 'https://pv.test'})
        self.world.on('POST', 'https://pv.test/switchboard/v1/token',
                      (400, {'error': {'code': 'invalid_code', 'message': 'That code was already used.'}}))
        page = self.client.get(reverse('building_callback'), {'state': Connection.objects.get().state, 'code': 'x'}, follow=True)
        self.assertContains(page, 'That code was already used.')
        self.assertEqual(Connection.objects.count(), 0)
        self.assertEqual(self.client.get(reverse('building_callback'), {'state': 'made-up', 'code': 'x'}).status_code, 302)

    def test_logo_comes_from_the_manifest_and_is_only_ever_an_image(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64"/></svg>'
        self.world.on('GET', 'https://bt.test/.well-known/switchboard', (200, {
            **PV_MANIFEST, 'building': 'bell-tower', 'name': 'Bell Tower', 'icon': '/static/mark.svg',
            'authorize_url': 'https://bt.test/a', 'token_url': 'https://bt.test/t', 'api_base': 'https://bt.test/v1'}))
        self.world.on('GET', 'https://bt.test/static/mark.svg', (200, svg))
        self.client.post(reverse('building_connect'), {'address': 'bt.test'})
        connection = Connection.objects.get()
        self.assertEqual(connection.icon_type, 'image/svg+xml')
        tile = buildings.look(connection.building, connection.name, connection)
        self.assertTrue(tile['img'].startswith(reverse('building_icon', args=[connection.pk])))
        response = self.client.get(reverse('building_icon', args=[connection.pk]))
        self.assertEqual((response.content, response['Content-Type']), (svg, 'image/svg+xml'))
        self.assertIn("default-src 'none'", response['Content-Security-Policy'])
        # Not an image: the old logo stays.
        self.world.on('GET', 'https://bt.test/static/mark.svg', (200, b'<html><script>alert(1)</script></html>'))
        self.assertFalse(buildings.fetch_icon(connection))
        self.assertEqual(connection.icon_type, 'image/svg+xml')

    def test_known_buildings_have_a_logo_without_asking_and_others_get_initials(self):
        pavilion = connect(PV_MANIFEST, 'pv.test')
        self.assertEqual(buildings.look('pavilion', 'Pavilion', pavilion)['img'], '/static/board/buildings/pavilion.svg')
        self.assertEqual(buildings.look('bell-tower', 'Bell Tower')['code'], 'BT')
        self.assertEqual(self.client.get(reverse('building_icon', args=[pavilion.pk])).status_code, 404)
        self.assertContains(self.client.get(reverse('buildings')), '/static/board/buildings/pavilion.svg')

    def test_not_a_building(self):
        self.world.on('GET', 'https://example.org/.well-known/switchboard', (200, b'<html>hello</html>'))
        page = self.client.post(reverse('building_connect'), {'address': 'example.org'}, follow=True)
        self.assertContains(page, 'answer like a Hamlet building')
        self.assertEqual(Connection.objects.count(), 0)

    def test_reconnecting_keeps_the_same_connection(self):
        pv = connect(PV_MANIFEST, 'pv.test')
        pv.status = Connection.BROKEN
        pv.save()
        self.world.on('GET', 'https://pv.test/.well-known/switchboard', (200, PV_MANIFEST))
        self.client.post(reverse('building_connect'), {'address': 'https://pv.test'})
        self.world.on('POST', 'https://pv.test/switchboard/v1/token', (200, {'api_key': 'sbk_new', 'webhook_secret': 'n'}))
        self.client.get(reverse('building_callback'), {'state': Connection.objects.get().state, 'code': 'c'})
        again = Connection.objects.get()
        self.assertEqual((again.pk, again.status, again.api_key), (pv.pk, 'connected', 'sbk_new'))

    def test_disconnect_tells_the_building_and_pauses_workflows(self):
        self.th, self.pv = connect(TH_MANIFEST, 'th.test'), connect(PV_MANIFEST, 'pv.test')
        workflow = self.recipe()
        self.world.on('DELETE', 'https://pv.test/switchboard/v1/connection', (200, {'ok': True}))
        self.client.post(reverse('building_disconnect', args=[self.pv.pk]))
        self.assertEqual(len(self.world.to('https://pv.test/switchboard/v1/connection')), 1)
        workflow.refresh_from_db()
        self.assertFalse(workflow.enabled)
        self.assertIn('disconnected', ' '.join(nodes.problems(workflow.steps, {self.th.id: self.th})))


class SignInPauseTests(Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.logout()

    def sign_in(self, username='andrew', password='nope'):
        return self.client.post(reverse('login'), {'username': username, 'password': password})

    def test_too_many_wrong_passwords_pause_that_username(self):
        for _ in range(settings.SIGN_IN_TRIES):
            self.assertContains(self.sign_in(), 'and password don&#x27;t match')
        paused = self.sign_in(password='correct horse')     # even the right password waits
        self.assertEqual(paused.status_code, 429)
        self.assertContains(paused, 'Wait 15 minutes', status_code=429)
        self.assertNotIn('_auth_user_id', self.client.session)
        get_user_model().objects.create_superuser('maria', password='another horse')
        self.assertRedirects(self.sign_in('maria', 'another horse'), reverse('workflows'))   # others still can

    def test_the_count_ignores_case_and_covers_names_nobody_has(self):
        for _ in range(settings.SIGN_IN_TRIES):
            self.sign_in('Nobody')
        self.assertEqual(self.sign_in('nobody').status_code, 429)     # says nothing about who exists
        for _ in range(settings.SIGN_IN_TRIES):
            self.sign_in('ANDREW')
        self.assertEqual(self.sign_in('andrew', 'correct horse').status_code, 429)

    def test_signing_in_clears_the_count(self):
        for _ in range(settings.SIGN_IN_TRIES - 1):
            self.sign_in()
        self.assertRedirects(self.sign_in(password='correct horse'), reverse('workflows'))
        self.client.logout()
        for _ in range(settings.SIGN_IN_TRIES - 1):
            self.sign_in()
        self.assertRedirects(self.sign_in(password='correct horse'), reverse('workflows'))


PRODUCTION_PROBE = """
import json, logging, django
django.setup()
from django.conf import settings
from django.core.management import call_command
from django.test import Client
call_command('migrate', verbosity=0)
django_handlers = logging.getLogger('django').handlers
print(json.dumps({
    'redirect': settings.SECURE_SSL_REDIRECT, 'hsts': settings.SECURE_HSTS_SECONDS,
    'errors_logged': any(isinstance(h, logging.StreamHandler) and not h.filters for h in django_handlers),
    'healthz': Client().get('/healthz').status_code, 'login': Client().get('/login/').status_code,
}))
"""


class ProductionSettingsTests(TestCase):
    """ENVIRONMENT=production, in a process of its own: settings are read once, at start."""

    def production(self, **env):
        folder = tempfile.mkdtemp()
        base = {k: v for k, v in os.environ.items()
                if k not in ('DATABASE_URL', 'ALLOWED_HOSTS', 'SECRET_KEY', 'HTTPS_REDIRECT', 'HSTS_SECONDS')}
        base.update({'ENVIRONMENT': 'production', 'SECRET_KEY': 'probe-key', 'ALLOWED_HOSTS': 'testserver',
                     'DATABASE_URL': f'sqlite:///{folder}/probe.sqlite3', 'SWITCHBOARD_WORKER': 'off',
                     'DJANGO_SETTINGS_MODULE': 'switchboard.settings'})
        base.update(env)
        base = {k: v for k, v in base.items() if v is not None}
        return subprocess.run([sys.executable, '-c', PRODUCTION_PROBE], env=base, capture_output=True, text=True,
                              cwd=Path(settings.BASE_DIR), timeout=60)

    def test_it_will_not_start_on_a_database_that_is_wiped_with_each_deploy(self):
        done = self.production(DATABASE_URL=None)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('Set DATABASE_URL', done.stderr)

    def test_it_will_not_start_without_its_host_names(self):
        done = self.production(ALLOWED_HOSTS=None)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('Set ALLOWED_HOSTS', done.stderr)

    def test_https_is_enforced_except_for_the_health_check_and_errors_reach_the_log(self):
        done = self.production()
        self.assertEqual(done.returncode, 0, done.stderr)
        probe = json.loads(done.stdout)
        self.assertEqual(probe, {'redirect': True, 'hsts': 3600, 'errors_logged': True, 'healthz': 200, 'login': 301})

    def test_https_redirect_can_be_switched_off_for_a_proxy_that_does_not_say_https(self):
        done = self.production(HTTPS_REDIRECT='off', HSTS_SECONDS='0')
        self.assertEqual(done.returncode, 0, done.stderr)
        probe = json.loads(done.stdout)
        # Served over plain http: no 301 to https, just the empty database's way to first-time setup.
        self.assertEqual((probe['redirect'], probe['hsts'], probe['login']), (False, 0, 302))


class PageTests(Base):
    def test_first_run_goes_to_setup(self):
        get_user_model().objects.all().delete()
        middleware._has_users = False
        self.assertRedirects(self.client.get('/'), reverse('setup'))
        response = self.client.post(reverse('setup'), {
            'org_name': 'Holy Eucharist', 'username': 'andrew', 'password': 'long enough', 'time_zone': 'America/Vancouver'})
        self.assertRedirects(response, reverse('buildings'))
        self.assertEqual(Settings.load().org_name, 'Holy Eucharist')
        self.assertRedirects(self.client.get(reverse('setup')), reverse('login'), fetch_redirect_response=False)

    def test_scripts_and_styles_change_address_when_edited_in_development(self):
        from .templatetags.board_tags import asset
        with self.settings(DEBUG=True):
            self.assertRegex(asset('board/board.css'), r'board\.css\?v=\d+$')
        with self.settings(DEBUG=False):
            self.assertNotIn('?v=', asset('board/board.css'))     # hashed names do that in production

    def test_the_rail_names_the_organisation_the_pages_and_who_is_signed_in(self):
        org = Settings.load()
        org.org_name = 'Holy Eucharist'
        org.save()
        html = self.client.get(reverse('runs')).content.decode()
        for text in ('<span class="rail-org">Holy Eucharist</span>', '<span class="rail-sub">Switchboard</span>',
                     '<span class="rail-me-name">andrew</span>', f'action="{reverse("logout")}" class="rail-foot"'):
            self.assertIn(text, html)
        self.assertEqual(html.count('class="rail-head"'), 4)        # Workflows, Runs, Buildings, Settings
        self.assertEqual(html.count('aria-current="page"'), 1)
        self.assertIn(f'href="{reverse("runs")}" class="rail-head" aria-current="page"', html)

    def test_the_sign_in_sunset_sits_quietly_behind_every_page(self):
        for name in ('workflows', 'runs', 'buildings', 'settings'):
            html = self.client.get(reverse(name)).content.decode()
            self.assertEqual(html.count('<div class="dusk" aria-hidden="true">'), 1, name)
        self.client.logout()
        html = self.client.get(reverse('login')).content.decode()
        self.assertIn('gate-sun', html)             # the sign-in screen keeps the one in colour
        self.assertNotIn('class="dusk"', html)

    def test_pages_need_sign_in(self):
        self.client.logout()
        for name in ('workflows', 'runs', 'buildings', 'settings'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 302, name)
        self.assertEqual(self.client.get(reverse('login')).status_code, 200)
        bad = self.client.post(reverse('login'), {'username': 'andrew', 'password': 'nope'})
        self.assertContains(bad, 'form-error')
        good = self.client.post(reverse('login'), {'username': 'andrew', 'password': 'correct horse'})
        self.assertRedirects(good, reverse('workflows'))

    def test_workflows_page_folders_filters_and_recipes(self):
        folder = Folder.objects.create(name='Volunteers')
        workflow = self.recipe()
        workflow.folder = folder
        workflow.save()
        Workflow.objects.create(name='Website form intake')
        Run.objects.create(workflow=workflow, status=Run.FAILED)
        page = self.client.get(reverse('workflows'))
        self.assertContains(page, '2 workflows · 1 running')
        self.assertContains(page, 'Needs attention')
        self.assertContains(page, 'Sync shifts to time clock')
        card = reverse('builder', args=[workflow.pk])
        self.assertContains(page, card)
        self.assertNotContains(self.client.get(reverse('workflows'), {'status': 'paused'}), card)
        self.assertNotContains(self.client.get(reverse('workflows'), {'folder': folder.pk}), 'Website form intake')
        self.assertContains(self.client.get(reverse('workflows'), {'q': 'website'}), 'Website form intake')

    def test_new_from_recipe_duplicate_move_delete(self):
        response = self.client.post(reverse('workflow_new'), {'recipe': 'staff-cards'})
        workflow = Workflow.objects.get()
        self.assertRedirects(response, reverse('builder', args=[workflow.pk]))
        self.assertEqual(len(workflow.steps), 7)
        self.client.post(reverse('workflow_duplicate', args=[workflow.pk]))
        copy = Workflow.objects.exclude(pk=workflow.pk).get()
        self.assertNotEqual(copy.steps[0]['uid'], workflow.steps[0]['uid'])
        self.assertEqual(copy.steps[0]['next'], {'main': copy.steps[1]['uid']})
        self.assertEqual(set(copy.steps[3]['next'].values()), {s['uid'] for s in copy.steps[4:]})
        self.assertIn(copy.steps[0]['uid'], copy.steps[1]['params']['email'])
        self.assertEqual(nodes.problems(copy.steps, {self.th.id: self.th, self.pv.id: self.pv}), [])
        folder = Folder.objects.create(name='Restaurant')
        self.client.post(reverse('workflow_move', args=[copy.pk]), {'folder': folder.pk})
        self.assertEqual(Workflow.objects.get(pk=copy.pk).folder, folder)
        self.client.post(reverse('workflow_delete', args=[copy.pk]))
        self.assertEqual(Workflow.objects.count(), 1)

    def test_runs_page(self):
        workflow = self.recipe()
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find', (200, {'found': False}))
        self.deliver(self.th, self.level_event())
        page = self.client.get(reverse('runs'))
        self.assertContains(page, 'Town Hall · Maria K. reached level 3')
        self.assertContains(page, 'so the workflow stopped here')
        self.assertContains(page, 'Switch')   # next in line, but it never got a turn
        self.assertNotContains(self.client.get(reverse('runs'), {'status': 'failed'}), 'Maria K.')
        self.assertContains(self.client.get(reverse('runs'), {'workflow': workflow.pk, 'days': 1}), 'Maria K.')

    def test_settings(self):
        self.client.post(reverse('settings'), {'op': 'org', 'org_name': 'Cathedral', 'time_zone': 'America/Vancouver', 'keep_days': '14'})
        org = Settings.load()
        self.assertEqual((org.org_name, org.time_zone, org.keep_days), ('Cathedral', 'America/Vancouver', 14))
        self.client.post(reverse('settings'), {'op': 'secret_add', 'name': 'telegram bot', 'value': 'abc123'})
        secret = Secret.objects.get()
        self.assertEqual((secret.name, secret.value), ('TELEGRAM_BOT', 'abc123'))
        page = self.client.get(reverse('settings'))
        self.assertContains(page, 'TELEGRAM_BOT')
        self.assertNotContains(page, 'abc123')
        self.client.post(reverse('settings'), {'op': 'user_add', 'username': 'dana', 'password': 'long enough'})
        self.assertTrue(get_user_model().objects.filter(username='dana').exists())
        self.client.post(reverse('settings'), {'op': 'user_remove', 'id': self.user.pk})
        self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())


class BuilderTests(Base):
    def post(self, name, workflow, body):
        return self.client.post(reverse(f'workflow_{name}', args=[workflow.pk]), json.dumps(body),
                                content_type='application/json')

    def test_builder_page_carries_the_catalog(self):
        workflow = self.recipe()
        page = self.client.get(reverse('builder', args=[workflow.pk]))
        self.assertContains(page, 'Staff card by volunteer level')
        data = page.context['data']
        self.assertEqual([b['name'] for b in data['catalog']['triggers']['buildings']], ['Pavilion', 'Town Hall'])
        self.assertIn(f'action:{self.pv.pk}:staff_card.issue', data['defs'])
        pavilion = data['catalog']['steps']['buildings'][0]
        self.assertEqual(pavilion['groups'], ['Staff', 'Staff card', 'Shift'])
        self.assertEqual(data['defs'][f'action:{self.pv.pk}:staff_card.issue']['group'], 'Staff card')
        self.assertEqual(data['problems'], [])

    def test_save_cleans_steps_and_pauses_a_broken_workflow(self):
        workflow = self.recipe()
        steps = workflow.steps + [{'uid': 'bad uid!', 'node': 'http'}, {'uid': 'x1', 'node': 'evil'},
                                  {'uid': 'h1', 'node': 'http', 'params': {'url': '', 'junk': {'a': 1}}}]
        steps[4]['next'] = {'main': 'h1'}       # after the $5 card
        response = self.post('save', workflow, {'name': '  Cards  ', 'steps': steps}).json()
        workflow.refresh_from_db()
        self.assertEqual(workflow.name, 'Cards')
        self.assertEqual(len(workflow.steps), 8)
        self.assertEqual(response['problems'], ['"Send an HTTP request" needs url.'])
        self.assertTrue(response['paused'])
        self.assertFalse(workflow.enabled)

    def test_toggle_refuses_until_it_can_run(self):
        workflow = Workflow.objects.create(name='New')
        self.assertFalse(self.post('toggle', workflow, {'on': True, 'steps': []}).json()['ok'])
        steps = [{'uid': 't', 'node': 'schedule', 'params': {'repeat': 'day', 'time': '08:00'}}]
        self.assertTrue(self.post('toggle', workflow, {'on': True, 'steps': steps}).json()['enabled'])
        workflow.refresh_from_db()
        self.assertIsNotNone(workflow.next_fire_at)
        self.post('toggle', workflow, {'on': False})
        workflow.refresh_from_db()
        self.assertEqual((workflow.enabled, workflow.next_fire_at), (False, None))
        self.assertIsNotNone(workflow.paused_at)

    def test_test_step_uses_sample_data_and_remembers_the_result(self):
        workflow = self.recipe(enabled=False)
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find', (200, {'found': True, 'staff_id': '12'}))
        trigger = self.post('test_step', workflow, {'steps': workflow.steps, 'uid': workflow.steps[0]['uid']}).json()
        self.assertEqual(trigger['output']['person']['name'], 'Maria K.')
        self.assertFalse(trigger['real'])
        result = self.post('test_step', workflow, {'steps': workflow.steps, 'uid': workflow.steps[1]['uid']}).json()
        self.assertEqual(result['output'], {'found': True, 'staff_id': '12'})
        self.assertEqual(self.world.calls[-1]['json'], {'email': 'maria@example.org'})
        workflow.refresh_from_db()
        self.assertEqual(workflow.samples[workflow.steps[1]['uid']], {'found': True, 'staff_id': '12'})
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find',
                      (422, {'error': {'code': 'invalid_params', 'message': 'Email is missing.'}}))
        failed = self.post('test_step', workflow, {'steps': workflow.steps, 'uid': workflow.steps[1]['uid']}).json()
        self.assertEqual((failed['ok'], failed['error']), (False, '422 · Email is missing.'))

    def test_listen_waits_for_the_trigger_event_to_really_happen(self):
        workflow = self.recipe(enabled=False)
        trigger = workflow.steps[0]['uid']
        body = {'steps': workflow.steps, 'uid': trigger}
        self.deliver(self.th, self.level_event(level=2, event_id='evt_old'))     # before listening
        start = self.post('listen', workflow, body).json()
        self.assertEqual((start['ok'], start['listening']), (True, True))
        body['after'] = start['after']
        self.assertTrue(self.post('listen', workflow, body).json()['listening'])
        self.deliver(self.th, {**self.level_event(event_id='evt_other'), 'type': 'shift.signed_up'})
        self.deliver(self.pv, {**self.level_event(event_id='evt_pv')})          # another building
        self.assertTrue(self.post('listen', workflow, body).json()['listening'])
        self.deliver(self.th, self.level_event(level=4, event_id='evt_new'))
        heard = self.post('listen', workflow, body).json()
        self.assertNotIn('listening', heard)
        self.assertEqual((heard['real'], heard['output']['level']), (True, 4))
        self.assertIn('Town Hall', heard['heard'])
        workflow.refresh_from_db()
        self.assertEqual(workflow.samples[trigger]['level'], 4)
        self.assertFalse(workflow.runs.exists())     # paused: hearing it ran nothing

    def test_webhook_test_url_answers_only_while_listening_and_runs_nothing(self):
        steps = [{'uid': 'w', 'node': 'webhook', 'next': {'main': 'h'}},
                 {'uid': 'h', 'node': 'http', 'params': {'url': 'https://example.test/x'}}]
        workflow = Workflow.objects.create(name='Hook', enabled=True, steps=steps)
        test_url = reverse('workflow_hook_test', args=[workflow.hook_token])
        call = lambda: self.client.post(test_url + '?from=crm', json.dumps({'order': 7}),  # noqa: E731
                                        content_type='application/json')
        self.assertEqual(call().status_code, 404)                 # nobody listening yet
        page = self.client.get(reverse('builder', args=[workflow.pk])).context['data']
        self.assertTrue(page['testHookUrl'].endswith(test_url))
        body = {'steps': steps, 'uid': 'w'}
        body['after'] = self.post('listen', workflow, body).json()['after']
        self.assertTrue(self.post('listen', workflow, body).json()['listening'])
        self.assertEqual(call().status_code, 200)
        self.assertEqual(call().status_code, 404)                 # caught one; closed again
        heard = self.post('listen', workflow, body).json()
        self.assertEqual((heard['output']['body'], heard['output']['query']), ({'order': 7}, {'from': 'crm'}))
        workflow.refresh_from_db()
        self.assertEqual(workflow.samples['w']['body'], {'order': 7})
        self.assertFalse(workflow.runs.exists())
        # Stopping closes the test URL; the production URL still starts the workflow.
        self.post('listen', workflow, {'steps': steps, 'uid': 'w'})
        self.post('listen', workflow, {'steps': steps, 'uid': 'w', 'stop': True})
        self.assertEqual(call().status_code, 404)
        self.world.on('POST', 'https://example.test/x', (200, {}))
        live = self.client.post(reverse('workflow_hook', args=[workflow.hook_token]), '{}', content_type='application/json')
        self.assertEqual(live.status_code, 202)
        self.assertEqual(workflow.runs.count(), 1)

    def test_webhook_test_url_closes_when_the_builder_stops_asking(self):
        steps = [{'uid': 'w', 'node': 'webhook'}]
        workflow = Workflow.objects.create(name='Hook', steps=steps)
        self.post('listen', workflow, {'steps': steps, 'uid': 'w'})
        Workflow.objects.filter(pk=workflow.pk).update(test_until=timezone.now() - datetime.timedelta(seconds=1))
        test_url = reverse('workflow_hook_test', args=[workflow.hook_token])
        self.assertEqual(self.client.post(test_url, '{}', content_type='application/json').status_code, 404)

    def test_listen_refuses_other_steps_and_broken_buildings(self):
        workflow = self.recipe(enabled=False)
        other = self.post('listen', workflow, {'steps': workflow.steps, 'uid': workflow.steps[1]['uid']})
        self.assertEqual(other.status_code, 400)
        Connection.objects.filter(pk=self.th.pk).update(status=Connection.BROKEN)
        broken = self.post('listen', workflow, {'steps': workflow.steps, 'uid': workflow.steps[0]['uid']}).json()
        self.assertFalse(broken['ok'])
        self.assertIn('Reconnect it in Buildings', broken['error'])

    def test_test_workflow_runs_it_as_a_test(self):
        workflow = self.recipe(enabled=False)
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff.find', (200, {'found': True, 'staff_id': '12'}))
        self.world.on('POST', 'https://pv.test/switchboard/v1/actions/staff_card.issue', (200, {'card_id': '7'}))
        result = self.post('test', workflow, {'steps': workflow.steps}).json()
        self.assertEqual((result['ok'], result['status']), (True, 'succeeded'))
        self.assertEqual(sorted(s['status'] for s in result['steps']), ['ok'] * 5 + ['skipped'] * 2)
        run = workflow.runs.get()
        self.assertTrue(run.is_test)
        self.assertNotContains(self.client.get(reverse('runs')), 'Test · Volunteer reached a level')
        self.assertContains(self.client.get(reverse('runs'), {'tests': 1}), 'Test · Volunteer reached a level')

    def test_json_calls_need_sign_in(self):
        workflow = self.recipe()
        self.client.logout()
        self.assertEqual(self.post('save', workflow, {}).status_code, 401)


class TransformTests(TestCase):
    """The Data and Date and time steps, on their own."""

    # A zone that still changes its clocks (British Columbia stays on daylight time from 2026).
    zone = zoneinfo.ZoneInfo('America/Los_Angeles')

    def test_conversions(self):
        self.assertEqual([transform.to_number(v) for v in ('12.50', '$1,200', 3, '7')], [12.5, 1200, 3, 7])
        with self.assertRaisesMessage(ValueError, '"abc" is not a number'):
            transform.to_number('abc')
        self.assertEqual([transform.to_integer('2.5'), transform.to_integer('2.9', 'down'), transform.to_integer('2.1', 'up'),
                          transform.to_integer('-2.5')], [3, 2, 3, -3])
        with self.assertRaisesMessage(ValueError, 'not a whole number'):
            transform.to_integer('2.5', 'exact')
        self.assertEqual([transform.to_text(12.5, 2), transform.to_text(1234567.891, None, True), transform.to_text('007'),
                          transform.to_text(3.0), transform.to_text(True), transform.to_text({'a': 1}), transform.to_text(1200, 0, True)],
                         ['12.50', '1,234,567.891', '007', '3', 'true', '{"a": 1}', '1,200'])
        self.assertEqual([transform.to_bool(v) for v in ('Yes', 'off', 1, 0, True, ' TRUE ')], [True, False, True, False, True, True])
        with self.assertRaisesMessage(ValueError, "isn't yes or no"):
            transform.to_bool('maybe')

    def test_calculate_and_change_text(self):
        self.assertEqual(transform.calculate('0.1', 'add', '0.2'), 0.3)          # no floating-point slop
        self.assertEqual(transform.calculate(10, 'divide', 4), 2.5)
        self.assertEqual(transform.calculate(10, 'divide', 3), 3.333333333333)
        self.assertEqual(transform.calculate(10, 'remainder', 3), 1)
        self.assertEqual(transform.calculate('2.675', 'round', places=2), 2.68)
        with self.assertRaisesMessage(ValueError, "Can't divide by zero"):
            transform.calculate(1, 'divide', 0)
        self.assertEqual(transform.change_text("maria o'neil-KOWALSKI", 'title'), "Maria O'neil-Kowalski")
        self.assertEqual(transform.change_text('  lots   of  space ', 'trim'), 'lots of space')
        self.assertEqual(transform.change_text('Cafe and Cafe', 'replace', 'Cafe', 'Café'), 'Café and Café')
        self.assertEqual(transform.change_text('Pavilion', 'first', length=3), 'Pav')

    def test_reading_dates(self):
        read = lambda v: transform.read_date(v, self.zone).iso()  # noqa: E731
        self.assertEqual(read('2026-11-28T09:00:00-08:00'), '2026-11-28T09:00:00-08:00')
        self.assertEqual(read('2026-11-28T17:00:00Z'), '2026-11-28T09:00:00-08:00')      # into our zone
        self.assertEqual(read('2026-11-28 09:00'), '2026-11-28T09:00:00-08:00')          # no zone: ours
        self.assertEqual(read('2026-11-28'), '2026-11-28')
        self.assertEqual(read('Nov 28, 2026'), '2026-11-28')
        self.assertEqual(read('Monday, November 23, 2026'), '2026-11-23')
        self.assertEqual(read('11/28/2026'), '2026-11-28')
        self.assertEqual(read('28/11/2026'), '2026-11-28')                               # can only be day first
        self.assertEqual(read(1795449600), '2026-11-23T08:00:00-08:00')
        self.assertEqual(read('1795449600000'), '2026-11-23T08:00:00-08:00')             # milliseconds
        with self.assertRaisesMessage(ValueError, '"next Tuesday" isn\'t a date Switchboard can read'):
            read('next Tuesday')

    def test_changing_dates(self):
        change = lambda *a: transform.change_date(a[0], self.zone, *a[1:])  # noqa: E731
        self.assertEqual(change('2026-11-28T09:00:00-08:00', 'subtract', 2, 'days'), '2026-11-26T09:00:00-08:00')
        self.assertEqual(change('2026-11-28', 'add', 1, 'weeks'), '2026-12-05')                 # a date stays a date
        self.assertEqual(change('2026-01-31', 'add', 1, 'months'), '2026-02-28')                # no February 31st
        self.assertEqual(change('2028-02-29', 'add', 1, 'years'), '2029-02-28')
        self.assertEqual(change('2026-11-28', 'add', 90, 'minutes'), '2026-11-28T01:30:00-08:00')
        # Over the clock change: a day later is the same time on the clock, 24 hours later is not.
        self.assertEqual(change('2026-03-07T09:00:00-08:00', 'add', 1, 'days'), '2026-03-08T09:00:00-07:00')
        self.assertEqual(change('2026-03-07T09:00:00-08:00', 'add', 24, 'hours'), '2026-03-08T10:00:00-07:00')
        with self.assertRaisesMessage(ValueError, 'Use a whole number of months'):
            change('2026-01-31', 'add', 1.5, 'months')

    def test_formatting_and_counting(self):
        when = '2026-11-23T20:05:00-08:00'
        formats = {key: transform.format_date(when, self.zone, key) for key, _ in transform.FORMATS}
        self.assertEqual(formats, {
            'iso': '2026-11-23T20:05:00-08:00', 'date': '2026-11-23', 'short': 'Nov 23, 2026',
            'long': 'Monday, November 23, 2026', 'datetime': 'Nov 23, 2026, 8:05 PM', 'mdy': '11/23/2026',
            'dmy': '23/11/2026', 'time': '8:05 PM', 'time24': '20:05', 'weekday': 'Monday', 'month': 'November',
            'year': 2026, 'unix': 1795493100})
        for key in ('short', 'long', 'datetime', 'mdy', 'iso'):            # what it writes, it can read back
            transform.read_date(formats[key], self.zone)
        self.assertEqual(transform.format_choices()[2], {'value': 'short', 'label': 'Nov 23, 2026'})
        count = lambda a, b, unit: transform.between(a, b, self.zone, unit)  # noqa: E731
        self.assertEqual(count('2026-11-23', '2026-11-28', 'days'), 5)
        self.assertEqual(count('2026-11-28', '2026-11-23', 'days'), -5)
        self.assertEqual(count('2026-11-23T20:00:00-08:00', '2026-11-24T08:00:00-08:00', 'days'), 0)
        self.assertEqual(count('2026-11-23T20:00:00-08:00', '2026-11-24T08:00:00-08:00', 'hours'), 12)
        self.assertEqual(count('1990-12-01', '2026-11-23', 'years'), 35)
        self.assertEqual(count('2026-01-31', '2026-02-28', 'months'), 1)       # as Change a date counts: Jan 31 + 1 month
        self.assertEqual(count('2026-01-31', '2026-03-01', 'months'), 1)


class HelperStepTests(Base):
    """The Data and Date steps in a workflow, and the Error output."""

    chat = 'https://chat.test/send'

    def run_steps(self, *steps):
        trigger = {'uid': 't', 'node': 'webhook', 'params': {}}
        if any('next' in step for step in steps):        # wired by hand: the trigger leads to the first
            trigger['next'] = {'main': steps[0]['uid']}
        workflow = Workflow.objects.create(name='Helpers', enabled=True, steps=[trigger, *steps])
        run = engine.start_run(workflow, {'body': {'points': '41.6', 'when': '2026-11-28T09:00:00-08:00',
                                                    'first': 'maria', 'last': 'KOWALSKI'}}, 'Test')
        return engine.execute(run)

    def test_steps_feed_each_other(self):
        self.world.on('POST', self.chat, (200, {'ok': True}))
        run = self.run_steps(
            {'uid': 'n', 'node': 'to_integer', 'params': {'value': '{{t.body.points}}', 'rounding': 'up'}},
            {'uid': 'c', 'node': 'calculate', 'params': {'value': '{{n.value}}', 'op': 'multiply', 'by': '2'}},
            {'uid': 'd', 'node': 'date_change', 'params': {'date': '{{t.body.when}}', 'direction': 'subtract',
                                                           'amount': '2', 'unit': 'days'}},
            {'uid': 'f', 'node': 'date_format', 'params': {'date': '{{d.value}}', 'format': 'long'}},
            {'uid': 's', 'node': 'set', 'params': {}, 'fields': [
                {'name': 'person.name', 'value': '{{t.body.first}} {{t.body.last}}'},
                {'name': 'points', 'value': '{{c.value}}'}, {'name': '', 'value': 'ignored'}]},
            {'uid': 'h', 'node': 'http', 'params': {'method': 'POST', 'url': self.chat,
                                                    'body': '{"points": {{s.points}}, "remind": "{{f.value}}"}'}},
        )
        self.assertEqual(run.status, Run.SUCCEEDED, run.error)
        self.assertEqual((run.context['n'], run.context['c']), ({'value': 42}, {'value': 84}))
        self.assertEqual(run.context['s'], {'person': {'name': 'maria KOWALSKI'}, 'points': 84})   # one token keeps the number
        self.assertEqual(self.world.to(self.chat)[0]['json'], {'points': 84, 'remind': 'Thursday, November 26, 2026'})

    def test_a_step_that_does_not_work_fails_the_run_by_default(self):
        run = self.run_steps({'uid': 'n', 'node': 'to_number', 'params': {'value': '{{t.body.first}}'}})
        self.assertEqual((run.status, run.failed_uid), (Run.FAILED, 'n'))
        self.assertEqual(run.error, '"maria" is not a number.')

    def test_the_error_output_carries_on_with_the_message(self):
        self.world.on('POST', self.chat, (200, {'ok': True}))
        self.world.on('POST', 'https://down.test/', (503, b'busy'))
        run = self.run_steps(
            {'uid': 'n', 'node': 'to_number', 'params': {'value': '{{t.body.first}}'}, 'on_error': 'branch',
             'next': {'main': 'ok', 'error': 'h'}},
            {'uid': 'ok', 'node': 'http', 'params': {'url': 'https://never.test/'}},
            {'uid': 'h', 'node': 'http', 'params': {'url': 'https://down.test/'}, 'on_error': 'branch',
             'next': {'error': 'tell'}},
            {'uid': 'tell', 'node': 'http', 'params': {'url': self.chat, 'body': '{{n.error}} / {{h.error}}'}},
        )
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual([s.uid for s in run.step_results.all()], ['t', 'n', 'h', 'tell'])
        self.assertEqual(self.world.to('https://never.test/'), [])
        self.assertEqual(len(self.world.to('https://down.test/')), 3)                 # retried before giving up
        self.assertIn('"maria" is not a number. / ', self.world.to(self.chat)[0]['raw'])
        step = run.step_results.get(uid='n')
        self.assertEqual((step.status, step.error, step.note),
                         (RunStep.OK, '"maria" is not a number.', "Didn't work, so it went out of Error"))
        page = self.client.get(reverse('runs') + f'?run={run.pk}&tests=1')
        self.assertContains(page, 'Didn&#x27;t work, so it went out of Error')
        # Nothing failed, so there is nothing to retry.
        self.assertFalse(engine.retry(run))

    def test_an_error_output_that_leads_nowhere_ends_the_run_quietly(self):
        run = self.run_steps({'uid': 'n', 'node': 'to_bool', 'params': {'value': 'maybe'}, 'on_error': 'branch'})
        self.assertEqual(run.status, Run.SUCCEEDED)

    def test_stop_with_an_error(self):
        run = self.run_steps({'uid': 'x', 'node': 'fail', 'params': {'message': '{{t.body.first}} is not in Pavilion'}})
        self.assertEqual((run.status, run.error, run.failed_uid), (Run.FAILED, 'maria is not in Pavilion', 'x'))
        self.assertEqual(nodes.ports({'node': 'fail'}), [])

    def post(self, name, workflow, body):
        return self.client.post(reverse(f'workflow_{name}', args=[workflow.pk]), json.dumps(body),
                                content_type='application/json')

    def test_builder_keeps_the_new_settings_and_tests_them(self):
        workflow = Workflow.objects.create(name='New')
        steps = [
            {'uid': 't', 'node': 'manual', 'params': {}, 'next': {'main': 's'}},
            {'uid': 's', 'node': 'set', 'params': {}, 'next': {'main': 'n'}, 'on_error': 'branch',
             'fields': [{'name': ' who ', 'value': '{{t.started_by}}'}, {'name': 'bad{{name}}', 'value': 'x'}, 'junk']},
            {'uid': 'n', 'node': 'to_number', 'params': {'value': '{{s.who}}'}, 'on_error': 'branch',
             'next': {'main': 'i', 'error': 'h'}},
            {'uid': 'i', 'node': 'if', 'params': {'left': '1'}, 'on_error': 'branch', 'next': {'true': 'h', 'error': 'h'}},
            {'uid': 'h', 'node': 'http', 'params': {'url': 'https://a.test', 'body': '{{n.error}}'}},
        ]
        answer = self.post('save', workflow, {'steps': steps}).json()
        self.assertEqual(answer['problems'], [])
        workflow.refresh_from_db()
        by_uid = {s['uid']: s for s in workflow.steps}
        self.assertEqual(by_uid['s']['fields'], [{'name': 'who', 'value': '{{t.started_by}}'}, {'name': '', 'value': 'x'}])
        self.assertEqual((by_uid['n']['on_error'], by_uid['n']['next']), ('branch', {'main': 'i', 'error': 'h'}))
        self.assertNotIn('on_error', by_uid['i'])                   # an If has no Error output
        self.assertEqual(by_uid['i']['next'], {'true': 'h'})
        # Set fields is worked out on the trigger's sample, so the step after it tests with real values.
        answer = self.post('test_step', workflow, {'steps': workflow.steps, 'uid': 'n'}).json()
        self.assertEqual((answer['ok'], answer['took'], answer['output']),
                         (True, 'Error', {'error': '"Andrew" is not a number.', 'branch': 'error'}))
        answer = self.post('test_step', workflow, {'steps': workflow.steps, 'uid': 's'}).json()
        self.assertEqual(answer['output'], {'who': 'Andrew'})
        steps[1]['fields'] = []
        answer = self.post('save', workflow, {'steps': steps}).json()
        self.assertEqual(answer['problems'], ['"Set fields" needs at least one field with a name.'])

    def test_picker_lists_the_steps_under_their_headings(self):
        workflow = Workflow.objects.create(name='New')
        data = self.client.get(reverse('builder', args=[workflow.pk])).context['data']
        steps = data['catalog']['steps']
        self.assertEqual([c['name'] for c in steps['categories']], ['Logic', 'Data', 'Date and time', 'Web'])
        groups = {d['id']: d['group'] for d in steps['basics']}
        self.assertEqual((groups['if'], groups['to_text'], groups['date_between'], groups['http']),
                         ('Logic', 'Data', 'Date and time', 'Web'))
        self.assertIn('date_format', data['builtins'])
        self.assertTrue(data['defs']['to_number']['can_fail_on'])
        self.assertFalse(data['defs']['switch']['can_fail_on'])


class ExpressionTests(Base):
    """What can go between {{ and }} besides one field."""

    ctx = {'s1': {'price': '12.50', 'qty': 3, 'first': 'maria', 'last': 'KOWALSKI', 'tags': ['a', 'b'],
                  'first name': 'Ana', 'when': '2026-11-28T09:00:00-08:00', 'paid': True, 'empty': ''},
           't': {'body': {'level': 4}}}

    def value(self, text):
        return templating.resolve(text, self.ctx, {'BOT': 'k3y'})

    def test_arithmetic_text_and_choices(self):
        self.assertEqual(self.value('{{ s1.price.toNumber() * s1.qty }}'), 37.5)
        self.assertEqual(self.value('{{ s1.qty * 2 + 1 }}'), 7)                      # * before +
        self.assertEqual(self.value('{{ (s1.qty + 1) * 2 }}'), 8)
        self.assertEqual(self.value('{{ 10 / 4 }}  {{ 10 % 4 }}  {{ -s1.qty }}'), '2.5  2  -3')
        self.assertEqual(self.value('{{ s1.price - 0.5 }}'), 12)                      # - turns text into numbers
        self.assertEqual(self.value('{{ s1.first.title() + " " + s1.last.title() }}'), 'Maria Kowalski')
        self.assertEqual(self.value('{{ t.body.level >= 3 ? "Gold" : "Silver" }}'), 'Gold')
        self.assertEqual(self.value('{{ s1.paid and not s1.empty }}'), True)
        self.assertEqual(self.value('{{ s1.empty.ifEmpty("n/a") }}'), 'n/a')
        self.assertEqual(self.value('{{ s1["first name"].upper() }}'), 'ANA')
        self.assertEqual(self.value('{{ s1.tags.join(" & ") }} / {{ s1.tags.length() }} / {{ s1.tags.0 }}'), 'a & b / 2 / a')
        self.assertEqual(self.value('{{ "2.4".toInt() }}'), 2)
        self.assertEqual(self.value('{{ secret.BOT }}'), 'k3y')
        self.assertEqual(self.value('{{ s1.when.minus(2, "days").format("long") }}'), 'Thursday, November 26, 2026')
        self.assertEqual(self.value('{{ "2026-11-23".until(s1.when, "day") }}'), 5)

    def test_one_field_is_still_a_field(self):
        self.assertEqual(self.value('{{s1.qty}}'), 3)
        self.assertEqual(self.value('{{ s1.first name }}'), 'Ana')                    # an old chip with a space
        self.assertEqual(templating.tokens_in('{{s1.qty}} {{ s1.price.toNumber() * t.body.level }}'),
                         [('s1', 'qty'), ('s1', 'price'), ('t', 'body.level')])
        self.assertEqual(templating.expressions_in('{{s1.qty}} and {{ s1.qty + 1 }}'), [' s1.qty + 1 '])

    def test_mistakes_say_what_is_wrong(self):
        for text, message in [
            ('{{ s1.first * 2 }}', '"maria" is not a number'),
            ('{{ s1.qty / 0 }}', "Can't divide by zero"),
            ('{{ s1.qty.explode() }}', 'There is no method called .explode()'),
            ('{{ s1.qty + }}', 'the expression ends too soon'),
            ('{{ s1.price.round(1, 2) }}', '.round() takes 0 to 1 values'),
            ('{{ __import__("os") }}', 'There is no function called __import__()'),
            ('{{ s1.when.plus(1, "fortnight") }}', '"fortnight" isn\'t a unit'),
        ]:
            with self.subTest(text), self.assertRaisesMessage(expressions.ExpressionError, message):
                self.value(text)

    def test_in_a_run_and_before_saving(self):
        self.world.on('POST', 'https://chat.test/send', (200, {'ok': True}))
        workflow = Workflow.objects.create(name='Sums', enabled=True, steps=[
            {'uid': 't', 'node': 'webhook', 'params': {}},
            {'uid': 's', 'node': 'set', 'params': {}, 'fields': [
                {'name': 'total', 'value': '{{ t.body.price.toNumber() * t.body.qty }}'},
                {'name': 'who', 'value': 'For {{ t.body.name.title() }}'}]},
            {'uid': 'h', 'node': 'http', 'params': {'url': 'https://chat.test/send', 'body': '{"total": {{ s.total + 1 }}}'}},
        ])
        run = engine.execute(engine.start_run(workflow, {'body': {'price': '2.5', 'qty': 4, 'name': 'ana'}}, 'Test'))
        self.assertEqual(run.status, Run.SUCCEEDED, run.error)
        self.assertEqual(run.context['s'], {'total': 10, 'who': 'For Ana'})
        self.assertEqual(self.world.to('https://chat.test/send')[0]['json'], {'total': 11})
        run = engine.execute(engine.start_run(workflow, {'body': {'price': 'free', 'qty': 4}}, 'Test'))
        self.assertEqual((run.status, run.failed_uid), (Run.FAILED, 's'))
        self.assertIn('In {{ t.body.price.toNumber() * t.body.qty }}: "free" is not a number', run.error)
        steps = workflow.steps + [{'uid': 'x', 'node': 'http', 'params': {'url': 'https://a.test', 'body': '{{ s.total * }} {{ nope.thing + 1 }}'}}]
        self.assertEqual(nodes.problems(steps, {}), [
            '"Send an HTTP request": {{ s.total * }} can\'t be read. the expression ends too soon.',
            '"Send an HTTP request": {{ nope.thing + 1 }} uses "nope", which isn\'t a step in this workflow. '
            'Drag the field in from the left instead.'])

    def test_preview_in_the_builder(self):
        workflow = Workflow.objects.create(name='New')
        steps = [{'uid': 't', 'node': 'manual', 'params': {}, 'next': {'main': 'h'}},
                 {'uid': 'h', 'node': 'http', 'params': {'url': 'https://a.test'}}]
        ask = lambda value: self.client.post(reverse('workflow_preview', args=[workflow.pk]), json.dumps(  # noqa: E731
            {'steps': steps, 'uid': 'h', 'value': value}), content_type='application/json').json()
        self.assertEqual(ask('Hi {{ t.started_by.upper() }}'), {'ok': True, 'value': 'Hi ANDREW', 'shown': 'Hi ANDREW'})
        self.assertEqual(ask('{{ t.started_by * 2 }}')['ok'], False)
        page = self.client.get(reverse('builder', args=[workflow.pk])).context['data']
        self.assertIn(('.toNumber()', '"12.50".toNumber() is 12.5'), page['expressionHelp'])


PO_MANIFEST = {
    'protocol': '1', 'building': 'post-office', 'name': 'Post Office', 'instance': 'Maple Grove',
    'authorize_url': 'https://po.test/switchboard/authorize',
    'token_url': 'https://po.test/switchboard/v1/token', 'api_base': 'https://po.test/switchboard/v1',
    'triggers': [
        {'type': 'telegram.command', 'title': 'Telegram command received', 'targeted': True,
         'summary': '/{command} from {person.first_name}',
         'fields': [{'key': 'command', 'type': 'string', 'example': 'pavilion'},
                    {'key': 'arguments', 'type': 'string', 'example': ''},
                    {'key': 'conversation', 'type': 'string', 'example': 'log_12'},
                    {'key': 'person.first_name', 'type': 'string', 'example': 'Taras'}]},
    ],
    'actions': [
        {'name': 'telegram.reply', 'kind': 'action', 'title': 'Reply in the chat', 'path': '/actions/telegram.reply',
         'params': [{'key': 'conversation', 'type': 'string', 'label': 'Conversation', 'required': True,
                     'from_trigger': 'conversation'},
                    {'key': 'text', 'type': 'string', 'label': 'Message', 'required': True, 'long': True, 'max_length': 4096},
                    {'key': 'replace', 'type': 'string', 'label': 'Put it in place of'}],
         'output': [{'key': 'message_id', 'type': 'string', 'example': 'tgm_12'}]},
        {'name': 'telegram.menu', 'kind': 'action', 'title': 'Send buttons and wait for a choice',
         'path': '/actions/telegram.menu', 'waits': {'seconds': 3600},
         'branches': {'param': 'buttons', 'label': 'Buttons', 'item': 'Button', 'max': 12,
                      'also': [{'key': 'timeout', 'label': 'No answer'}]},
         'params': [{'key': 'conversation', 'type': 'string', 'label': 'Conversation', 'required': True,
                     'from_trigger': 'conversation'},
                    {'key': 'text', 'type': 'string', 'label': 'Message', 'required': True, 'long': True}],
         'output': [{'key': 'message_id', 'type': 'string', 'example': 'tgm_12'},
                    {'key': 'choice', 'type': 'string', 'example': 'My last order'},
                    {'key': 'branch', 'type': 'string', 'example': 'c1'}]},
        {'name': 'telegram.question', 'kind': 'action', 'title': 'Ask a question and wait for the answer',
         'path': '/actions/telegram.question', 'waits': {},
         'params': [{'key': 'conversation', 'type': 'string', 'label': 'Conversation', 'required': True,
                     'from_trigger': 'conversation'},
                    {'key': 'text', 'type': 'string', 'label': 'Question', 'required': True, 'long': True}],
         'output': [{'key': 'message_id', 'type': 'string', 'example': 'tgm_13'},
                    {'key': 'answer', 'type': 'string', 'example': '0142'}]},
    ],
}


class ConversationTests(Base):
    """Steps that wait for a person and leave by the output they chose, settings filled from
    the trigger, and events a building sends to one workflow (PROTOCOL.md, sections 1 and 4)."""

    api = 'https://po.test/switchboard/v1/actions/'

    def setUp(self):
        super().setUp()
        self.po = connect(PO_MANIFEST, 'po.test')

    def action(self, uid, key, params=None, **more):
        return {'uid': uid, 'node': 'action', 'connection': self.po.id, 'key': key, 'params': params or {}, 'next': {}, **more}

    def menu_workflow(self, enabled=True, name='Pavilion menu'):
        steps = [
            {'uid': 't', 'node': 'event', 'connection': self.po.id, 'key': 'telegram.command', 'params': {}, 'next': {'main': 'm'}},
            self.action('m', 'telegram.menu', {'text': 'What do you want to do, {{t.person.first_name}}?'},
                        choices=[{'id': 'c1', 'label': 'My last order'}, {'id': 'c2', 'label': 'Gift card for {{t.person.first_name}}'}],
                        also=[{'id': 'timeout', 'label': 'No answer'}],
                        next={'c1': 'a', 'c2': 'b', 'timeout': 'late'}),
            self.action('a', 'telegram.reply', {'text': 'Your last order is ready.', 'replace': '{{m.message_id}}'}),
            self.action('b', 'telegram.reply', {'text': 'You chose {{m.choice}}.'}),
            self.action('late', 'telegram.reply', {'text': 'Still there?'}),
        ]
        return Workflow.objects.create(name=name, steps=steps, enabled=enabled)

    def command(self, event_id='evt_c1', workflow=None, command='pavilion'):
        envelope = {'id': event_id, 'type': 'telegram.command', 'occurred_at': '2026-12-17T10:00:00-08:00',
                    'subject': {'type': 'person', 'id': 'p_1'},
                    'data': {'command': command, 'arguments': '', 'conversation': 'log_12', 'person': {'first_name': 'Taras'}}}
        if workflow is not None:
            envelope['workflow'] = str(workflow.pk)
        return envelope

    def signed(self, name, args, body, secret='hush'):
        raw = json.dumps(body).encode()
        signature = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.client.post(reverse(name, args=args), raw, content_type='application/json',
                                headers={'X-Switchboard-Signature': signature})

    def answer(self, call, body, secret='hush'):
        """The building answering a waiting step at the address it was given."""
        token = call['headers']['X-Switchboard-Resume'].rsplit('/', 1)[1]
        return self.signed('building_resume', [self.po.hook_token, token], body, secret)

    def start_menu(self):
        workflow = self.menu_workflow()
        self.world.on('POST', self.api + 'telegram.menu', (202, {'message_id': 'tgm_12'}))
        self.world.on('POST', self.api + 'telegram.reply', (200, {'message_id': 'tgm_13'}))
        self.deliver(self.po, self.command(workflow=workflow))
        return workflow, workflow.runs.get()

    def test_the_manifest_is_one_switchboard_can_use(self):
        from . import schema
        self.assertEqual(schema.manifest_problems(PO_MANIFEST), ([], []))
        definition = nodes.describe(self.action('m', 'telegram.menu'), {self.po.id: self.po})
        self.assertEqual(definition['waits'], 3600)
        self.assertEqual(definition['branches']['also'], [{'id': 'timeout', 'label': 'No answer'}])
        text = next(p for p in definition['params'] if p['key'] == 'text')
        self.assertEqual((text['type'], text['value_type']), ('text', 'string'))

    def test_branches_that_make_no_sense_are_refused(self):
        from . import schema
        bad = json.loads(json.dumps(PO_MANIFEST))
        bad['actions'][1]['branches'] = {'label': 'Buttons'}
        bad['actions'][2]['branches'] = {'also': [{'key': 'main', 'label': 'Main'}]}
        errors, _notes = schema.manifest_problems(bad)
        self.assertEqual(len(errors), 2)
        self.assertIn('"branches" should name', errors[0])

    def test_a_menu_waits_and_the_run_goes_out_of_the_button_that_was_pressed(self):
        workflow, run = self.start_menu()
        self.assertEqual(run.status, Run.WAITING)
        self.assertIsNotNone(run.wait_until)
        call = self.world.to(self.api + 'telegram.menu')[0]
        self.assertEqual(call['json'], {
            'conversation': 'log_12', 'text': 'What do you want to do, Taras?',
            'buttons': [{'value': 'c1', 'label': 'My last order'}, {'value': 'c2', 'label': 'Gift card for Taras'}]})
        self.assertTrue(call['headers']['X-Switchboard-Resume'].startswith(
            f'{Settings.load().public_url.rstrip("/")}/hooks/building/{self.po.hook_token}/resume/'))
        waiting = run.step_results.get(uid='m')
        self.assertEqual((waiting.status, waiting.output), (RunStep.WAITING, {'message_id': 'tgm_12'}))
        self.assertEqual(self.world.to(self.api + 'telegram.reply'), [])

        self.assertEqual(self.answer(call, {'branch': 'c2', 'output': {'choice': 'Gift card for Taras'}}, secret='wrong').status_code, 401)
        response = self.answer(call, {'branch': 'c2', 'output': {'choice': 'Gift card for Taras'}})
        self.assertEqual(response.status_code, 200)
        run.refresh_from_db()
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual(run.context['m'], {'message_id': 'tgm_12', 'choice': 'Gift card for Taras', 'branch': 'c2'})
        replies = self.world.to(self.api + 'telegram.reply')
        self.assertEqual([r['json']['text'] for r in replies], ['You chose Gift card for Taras.'])
        self.assertEqual(replies[0]['json']['conversation'], 'log_12')     # filled from the trigger
        self.assertEqual(len(self.world.to(self.api + 'telegram.menu')), 1)   # the menu was not sent again
        # One answer per wait.
        self.assertEqual(self.answer(call, {'branch': 'c1'}).status_code, 410)

    def test_the_runs_page_shows_a_waiting_run(self):
        _workflow, run = self.start_menu()
        page = self.client.get(reverse('runs') + f'?run={run.pk}').content.decode()
        self.assertIn('Waiting for an answer', page)
        self.assertIn('hourglass_top', page)

    def test_an_answer_naming_no_output_fails_the_run(self):
        _workflow, run = self.start_menu()
        call = self.world.to(self.api + 'telegram.menu')[0]
        self.assertEqual(self.answer(call, {'branch': 'nope'}).status_code, 200)
        run.refresh_from_db()
        self.assertEqual((run.status, run.failed_uid), (Run.FAILED, 'm'))

    def test_nobody_answering_goes_out_of_the_timeout_output(self):
        _workflow, run = self.start_menu()
        self.assertEqual(engine.expire_waits(), 0)
        self.assertEqual(engine.expire_waits(timezone.now() + datetime.timedelta(hours=2)), 1)
        run.refresh_from_db()
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual(run.context['m']['branch'], 'timeout')
        self.assertEqual([r['json']['text'] for r in self.world.to(self.api + 'telegram.reply')], ['Still there?'])
        call = self.world.to(self.api + 'telegram.menu')[0]
        self.assertEqual(self.answer(call, {'branch': 'c1'}).status_code, 410)

    def test_a_question_carries_on_with_the_answer_or_stops_when_none_comes(self):
        steps = [
            {'uid': 't', 'node': 'event', 'connection': self.po.id, 'key': 'telegram.command', 'params': {}, 'next': {'main': 'q'}},
            self.action('q', 'telegram.question', {'text': 'What is your order number?'}, next={'main': 'r'}),
            self.action('r', 'telegram.reply', {'text': 'Looking for order {{q.answer}}.'}),
        ]
        workflow = Workflow.objects.create(name='Order status', steps=steps, enabled=True)
        self.assertEqual(nodes.problems(steps, {self.po.id: self.po}), [])
        self.world.on('POST', self.api + 'telegram.question', (202, {'message_id': 'tgm_13'}))
        self.world.on('POST', self.api + 'telegram.reply', (200, {'message_id': 'tgm_14'}))
        self.deliver(self.po, self.command('evt_q1', workflow))
        self.deliver(self.po, self.command('evt_q2', workflow))
        second, first = workflow.runs.all()
        self.assertEqual((first.status, second.status), (Run.WAITING, Run.WAITING))
        calls = self.world.to(self.api + 'telegram.question')
        self.assertEqual(self.answer(calls[0], {'output': {'answer': '0142'}}).status_code, 200)
        first.refresh_from_db()
        self.assertEqual(first.status, Run.SUCCEEDED)
        self.assertEqual(self.world.to(self.api + 'telegram.reply')[0]['json']['text'], 'Looking for order 0142.')
        engine.expire_waits(timezone.now() + datetime.timedelta(days=2))
        second.refresh_from_db()
        self.assertEqual(second.status, Run.STOPPED)
        self.assertIn('Nobody answered', second.step_results.get(uid='q').note)

    def test_an_action_that_had_nothing_to_wait_for_carries_on_at_once(self):
        workflow = self.menu_workflow()
        self.world.on('POST', self.api + 'telegram.menu', (200, {'message_id': 'tgm_12', 'branch': 'c1', 'choice': 'My last order'}))
        self.world.on('POST', self.api + 'telegram.reply', (200, {'message_id': 'tgm_12'}))
        self.deliver(self.po, self.command(workflow=workflow))
        run = workflow.runs.get()
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual(self.world.to(self.api + 'telegram.reply')[0]['json'],
                         {'conversation': 'log_12', 'text': 'Your last order is ready.', 'replace': 'tgm_12'})

    def test_a_wait_inside_a_loop_picks_up_at_the_same_item(self):
        steps = [
            {'uid': 't', 'node': 'webhook', 'params': {}, 'next': {'main': 'l'}},
            {'uid': 'l', 'node': 'loop', 'params': {'list': '{{t.body.chats}}'}, 'next': {'each': 'q', 'done': 'r'}},
            self.action('q', 'telegram.question', {'conversation': '{{l.item}}', 'text': 'Coming?'}, next={'main': 'e'}),
            self.action('e', 'telegram.reply', {'conversation': '{{l.item}}', 'text': 'You said {{q.answer}}'}),
            self.action('r', 'telegram.reply', {'conversation': 'log_9', 'text': 'Everyone answered'}),
        ]
        workflow = Workflow.objects.create(name='Ask around', steps=steps, enabled=True)
        self.world.on('POST', self.api + 'telegram.question', (202, {'message_id': 'tgm_1'}))
        self.world.on('POST', self.api + 'telegram.reply', (200, {'message_id': 'tgm_2'}))
        run = engine.start_run(workflow, {'body': {'chats': 'log_1, log_2'}}, 'Webhook')
        engine.execute(run)
        for said in ('yes', 'no'):
            run.refresh_from_db()
            self.assertEqual(run.status, Run.WAITING)
            self.answer(self.world.to(self.api + 'telegram.question')[-1], {'output': {'answer': said}})
        run.refresh_from_db()
        self.assertEqual(run.status, Run.SUCCEEDED)
        self.assertEqual([c['json']['conversation'] for c in self.world.to(self.api + 'telegram.question')], ['log_1', 'log_2'])
        self.assertEqual([c['json']['text'] for c in self.world.to(self.api + 'telegram.reply')],
                         ['You said yes', 'You said no', 'Everyone answered'])

    def test_a_building_reads_the_workflows_that_start_with_its_trigger(self):
        on = self.menu_workflow()
        off = self.menu_workflow(enabled=False, name='A draft')
        self.recipe()       # starts with Town Hall's event: not listed
        response = self.signed('building_workflows', [self.po.hook_token], {'trigger': 'telegram.command'})
        self.assertEqual(response.status_code, 200)
        base = Settings.load().public_url.rstrip('/')
        self.assertEqual(response.json()['workflows'], [
            {'id': str(off.pk), 'name': 'A draft', 'enabled': False, 'url': f'{base}/workflows/{off.pk}/'},
            {'id': str(on.pk), 'name': 'Pavilion menu', 'enabled': True, 'url': f'{base}/workflows/{on.pk}/'}])
        self.assertEqual(self.signed('building_workflows', [self.po.hook_token], {'trigger': 'telegram.command'}, 'wrong').status_code, 401)
        self.assertEqual(self.signed('building_workflows', [self.po.hook_token], {'trigger': 'nope'}).status_code, 422)

    def test_an_event_for_one_workflow_starts_only_that_one(self):
        first, second = self.menu_workflow(name='One'), self.menu_workflow(name='Two')
        paused = self.menu_workflow(enabled=False, name='Paused')
        Workflow.objects.filter(pk=paused.pk).update(paused_at=timezone.now() - datetime.timedelta(minutes=5))
        self.world.on('POST', self.api + 'telegram.menu', (202, {'message_id': 'tgm_12'}))
        response = self.deliver(self.po, self.command('evt_1', second))
        self.assertEqual(response.json()['runs'], 1)
        self.assertEqual((first.runs.count(), second.runs.count()), (0, 1))
        # For a workflow that is switched off nothing starts, and the building is told so.
        response = self.deliver(self.po, self.command('evt_2', paused))
        self.assertEqual(response.json()['runs'], 0)
        paused.refresh_from_db()
        self.assertEqual([e.event_id for e in engine.missed_events(paused)], ['evt_2'])
        # Without a workflow named, every listener starts.
        self.assertEqual(self.deliver(self.po, self.command('evt_3')).json()['runs'], 2)
        self.assertEqual([e.event_id for e in engine.missed_events(paused)], ['evt_2', 'evt_3'])

    def test_the_conversation_is_only_asked_for_when_the_trigger_cannot_give_it(self):
        connections = {c.id: c for c in Connection.objects.all()}
        workflow = self.menu_workflow()
        self.assertEqual(nodes.problems(workflow.steps, connections), [])
        steps = [{'uid': 't', 'node': 'manual', 'params': {}, 'next': {'main': 'a'}},
                 self.action('a', 'telegram.reply', {'text': 'Hello'})]
        self.assertEqual(nodes.problems(steps, connections), ['"Reply in the chat" needs conversation.'])

    def test_the_builder_keeps_a_menus_buttons_and_wires(self):
        workflow = self.menu_workflow()
        steps = json.loads(json.dumps(workflow.steps))
        steps[1]['choices'].append({'id': 'timeout', 'label': 'Clashes with a fixed output'})
        steps[1]['also'] = [{'id': 'made_up', 'label': 'Not in the manifest'}]
        steps[1]['next']['made_up'] = 'a'
        response = self.client.post(reverse('workflow_save', args=[workflow.pk]),
                                    json.dumps({'name': workflow.name, 'steps': steps}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        workflow.refresh_from_db()
        menu = workflow.steps[1]
        self.assertEqual([c['id'] for c in menu['choices']], ['c1', 'c2'])
        self.assertEqual(menu['also'], [{'id': 'timeout', 'label': 'No answer'}])
        self.assertEqual(menu['next'], {'c1': 'a', 'c2': 'b', 'timeout': 'late'})
        self.assertEqual(nodes.ports(menu), ['c1', 'c2', 'timeout'])
        self.assertEqual(nodes.port_label(menu, 'c1'), 'My last order')
        page = self.client.get(reverse('builder', args=[workflow.pk])).content.decode()
        self.assertIn('"branches"', page)
        # A menu with no button, or one without text, can't be switched on.
        menu['choices'] = [{'id': 'c1', 'label': ''}]
        self.assertIn('"Send buttons and wait for a choice": every button needs some text.',
                      nodes.problems(workflow.steps, {c.id: c for c in Connection.objects.all()}))

    def test_testing_a_waiting_step_alone_sends_it_without_waiting(self):
        workflow = self.menu_workflow(enabled=False)
        self.world.on('POST', self.api + 'telegram.menu', (200, {'message_id': 'tgm_12'}))
        response = self.client.post(reverse('workflow_test_step', args=[workflow.pk]),
                                    json.dumps({'steps': workflow.steps, 'uid': 'm'}), content_type='application/json')
        answer = response.json()
        self.assertTrue(answer['ok'], answer)
        call = self.world.to(self.api + 'telegram.menu')[0]
        self.assertNotIn('X-Switchboard-Resume', call['headers'])
        self.assertEqual(call['json']['conversation'], 'log_12')       # the trigger's sample
        self.assertEqual(answer['output']['message_id'], 'tgm_12')
        self.assertIn('waits here', answer['hint'])
