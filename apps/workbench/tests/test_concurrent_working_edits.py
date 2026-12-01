"""Concurrency/recovery scenarios. Prepared for the single final validation run."""
import copy
import tempfile
import types
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from workbench.settings_operations import SettingsOperations, settings_scope, settings_token
from workbench.settings_snapshots import remember
from workbench.studio.engine import Conflict


class Client:
    target_id = 'local'
    base = 'http://127.0.0.1:17777'
    catalog_identity = 'catalog-md5-v1:' + 'a' * 32
    access_mode = 'full'

    def __init__(self):
        self.settings = {'Exposure2012': 0, 'Temperature': 6150, 'Tint': 17}
        self.name = 'TRLR'
        self.jobs = {}
        self.writes = 0
        self.fail_write_wait = False
        self.fail_readback = False

    def pin(self):
        return self

    def get_job(self, job_id):
        return self.jobs[job_id]

    def find_jobs(self, request_id):
        return [j for j in self.jobs.values() if j['params'].get('request_id') == request_id]


class Reader:
    def __init__(self, root, client):
        self.client = client

    def probe(self):
        return {'catalog_identity': self.client.catalog_identity, 'access_mode': 'full',
                'capabilities': {'in_place_settings_v1': True, 'field_guard_v1': True}}

    def snapshot(self, photo_uuid, identity):
        return {'photo': {'uuid': photo_uuid, 'copy_name': self.client.name,
                          'is_virtual_copy': True, 'edit_protected': False},
                'settings': copy.deepcopy(self.client.settings)}

    def run(self, command, params, *, catalog_identity, on_submitted=None):
        job_id = str(uuid.uuid4())
        bound = {**params, 'expected_catalog_identity': catalog_identity}
        self.client.jobs[job_id] = {'job_id': job_id, 'command': command, 'params': bound,
                                    'status': 'queued', 'result': None}
        if on_submitted:
            on_submitted(job_id)
        if command == 'apply_candidate':
            self.client.settings.update(params['settings'])
            self.client.writes += 1
            receipt = {'after': copy.deepcopy(self.client.settings)}
            self.client.jobs[job_id].update(status='done', result={'ok': True, 'data': receipt})
            if self.client.fail_write_wait:
                self.client.fail_write_wait = False
                raise TimeoutError('caller lost write receipt')
            return receipt
        if command == 'get_develop_snapshot':
            if self.client.fail_readback:
                self.client.fail_readback = False
                raise TimeoutError('readback caller interrupted')
            self.client.jobs[job_id].update(status='done', result={'ok': True, 'data': {}})
            return self.snapshot(params['photo_uuid'], catalog_identity)
        raise AssertionError(command)


class ConcurrentWorkingEditTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.client = Client()
        self.wb = types.SimpleNamespace(store=types.SimpleNamespace(root=self.root), lrops=self.client)
        self.operations = SettingsOperations(self.wb)
        self.patch_reader = patch('workbench.settings_operations.Studio', Reader)
        self.patch_reader.start()
        self.addCleanup(self.patch_reader.stop)

    def observe(self):
        probe = Reader(self.root, self.client).probe()
        token = settings_token('copy', self.client.settings, probe, self.client, self.client.name)
        remember(self.root, token, settings_scope('copy', probe, self.client), self.client.settings)
        return token

    def apply(self, token, settings, request=None):
        return self.operations.apply('copy', settings, token, request or str(uuid.uuid4()), render=False)

    def test_disjoint_user_edit_and_ordinary_rename_survive(self):
        token = self.observe()
        self.client.settings['Temperature'] = 4900
        self.client.name = '交付留档 portrait'
        result = self.apply(token, {'Exposure2012': .3})
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(self.client.settings['Temperature'], 4900)
        self.assertEqual(self.client.settings['Exposure2012'], .3)
        self.assertEqual(self.client.writes, 1)

    def test_same_field_change_is_not_overwritten(self):
        token = self.observe()
        self.client.settings['Exposure2012'] = .7
        with self.assertRaisesRegex(Conflict, 'Exposure2012'):
            self.apply(token, {'Exposure2012': .3})
        self.assertEqual(self.client.settings['Exposure2012'], .7)
        self.assertEqual(self.client.writes, 0)

    def test_confirmed_write_read_failure_does_not_hold_claim(self):
        token = self.observe()
        self.client.fail_readback = True
        first = self.apply(token, {'Exposure2012': .3})
        self.assertEqual(first['status'], 'readback_pending')
        second = self.apply(self.observe(), {'Tint': 11})
        self.assertEqual(second['status'], 'completed')
        self.assertEqual(self.client.writes, 2)

    def test_lost_write_receipt_does_not_block_the_next_edit_or_replay(self):
        token = self.observe()
        self.client.fail_write_wait = True
        first = self.apply(token, {'Exposure2012': .3})
        self.assertEqual(first['status'], 'unknown')
        second = self.apply(self.observe(), {'Tint': 11})
        self.assertEqual(second['status'], 'completed')
        self.assertEqual(self.operations.get(first['operation_id'])['status'], 'unknown')
        summary = self.operations.reconcile(first['operation_id'])
        recovered = self.operations.get(first['operation_id'], details=True)
        self.assertEqual(recovered['status'], 'reconciled_current_state')
        self.assertTrue(summary['recovery']['historical_result_known'])
        self.assertNotIn('historical_result', summary['recovery'])
        self.assertEqual(recovered['recovery']['historical_result'],
                         self.client.jobs[first['jobs']['write']]['result'])
        self.assertEqual(recovered['recovery']['historical_result']['data']['after']['Tint'], 17)
        self.assertEqual(recovered['recovery']['current']['Tint'], 11)
        self.assertNotIn('preview', recovered)
        self.assertEqual(self.client.writes, 2)

    def test_recovery_persists_failed_job_result_even_if_current_observation_fails(self):
        self.client.fail_write_wait = True
        first = self.apply(self.observe(), {'Exposure2012': .3})
        operation_id = first['operation_id']
        receipt = {'ok': False, 'error': 'Lightroom rejected the write'}
        self.client.jobs[first['jobs']['write']].update(status='failed', result=receipt)
        self.client.fail_readback = True
        with self.assertRaisesRegex(TimeoutError, 'readback caller interrupted'):
            self.operations.reconcile(operation_id)
        recovered = SettingsOperations(self.wb).get(operation_id, details=True)
        self.assertEqual(recovered['status'], 'unknown')
        self.assertTrue(recovered['recovery']['historical_result_known'])
        self.assertEqual(recovered['recovery']['historical_result'], receipt)
        self.assertNotIn('current', recovered['recovery'])

    def test_legacy_reconciled_record_backfills_receipt_without_a_new_sdk_read(self):
        self.client.fail_write_wait = True
        first = self.apply(self.observe(), {'Exposure2012': .3})
        operation_id = first['operation_id']
        self.operations.reconcile(operation_id)
        legacy = self.operations.get(operation_id, details=True)
        original_receipt = legacy['recovery'].pop('historical_result')
        self.operations._save(legacy)
        self.client.settings['Tint'] = 11
        with patch.object(Reader, 'probe', side_effect=AssertionError('backfill only reads the Bridge')):
            self.operations.reconcile(operation_id)
        recovered = self.operations.get(operation_id, details=True)
        self.assertEqual(recovered['recovery']['current'], legacy['recovery']['current'])
        self.assertEqual(recovered['recovery']['observed_at'], legacy['recovery']['observed_at'])
        self.assertEqual(recovered['recovery']['historical_result'], original_receipt)

    def test_duplicate_request_does_not_write_twice(self):
        token, request = self.observe(), str(uuid.uuid4())
        first = self.apply(token, {'Exposure2012': .3}, request)
        second = self.apply(token, {'Exposure2012': .3}, request)
        self.assertEqual(first['operation_id'], second['operation_id'])
        self.assertEqual(self.client.writes, 1)

    def test_no_copy_lock_when_an_old_write_has_an_unresolved_dispatch(self):
        self.client.fail_write_wait = True
        first = self.apply(self.observe(), {'Exposure2012': .3})
        self.client.jobs[first['jobs']['write']]['status'] = 'dispatched'
        second = self.apply(self.observe(), {'Temperature': 4900})
        self.assertEqual(second['status'], 'completed')
        self.assertEqual(self.operations.get(first['operation_id'])['status'], 'unknown')
