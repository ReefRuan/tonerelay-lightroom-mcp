"""Full-inventory recovery reads the original job without more SDK work."""
import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from workbench.lrops import JobNotFound, JobPending, JobWaitExpired, LrOpsError, ProbeUnavailable
from workbench.studio.engine import Studio
from workbench.targets import LrOpsRouter, Target


CATALOG = 'catalog-md5-v1:0123456789abcdef0123456789abcdef'
JOB_ID = '00000000-0000-4000-8000-000000000001'
PROBE = {
    'catalog_identity': CATALOG, 'access_mode': 'full', 'catalog_authorized': True,
    'capabilities': {'expected_catalog_identity': True, 'expected_access_mode': True,
                     'develop_snapshot': True},
}
INVENTORY = {'count': 1, 'photos': [{'uuid': 'photo-one', 'file_name': 'one.jpg'}]}


def inventory_job(status='done', *, ok=True):
    return {
        'job_id': JOB_ID, 'command': 'list_photos', 'status': status,
        'params': {'limit': 100000, 'inventory_target_id': 'target-one',
                   'expected_catalog_identity': CATALOG,
                   'expected_access_mode': 'full'},
        'result': {'ok': ok, 'data': copy.deepcopy(INVENTORY),
                   'error': None if ok else 'Catalog authorization changed'},
    }


class InventoryClient:
    def __init__(self):
        self.catalog_identity, self.access_mode = CATALOG, 'full'
        self.target_id, self.calls, self.reads = 'target-one', [], []
        self.job = inventory_job()
        self.error = None

    def run(self, command, params=None):
        self.calls.append((command, copy.deepcopy(params)))
        if self.error and self.error.command == command:
            raise self.error
        if command == 'probe_client':
            return copy.deepcopy(PROBE)
        if command == 'list_photos':
            return copy.deepcopy(INVENTORY)
        raise AssertionError('unexpected SDK work: ' + command)

    def get_job(self, job_id):
        self.reads.append(job_id)
        return copy.deepcopy(self.job)


class StudioPhotosTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = InventoryClient()
        self.studio = Studio(Path(self.tmp.name), self.client)

    def test_no_arguments_keep_original_success_shape(self):
        self.assertEqual(self.studio.photos(), {**INVENTORY, 'catalog': PROBE})
        self.assertEqual([command for command, _ in self.client.calls],
                         ['probe_client', 'list_photos'])
        self.assertEqual(self.client.calls[-1][1]['inventory_target_id'], 'target-one')
        self.assertEqual(self.client.reads, [])

    def test_initial_accepted_timeout_preserves_job_id_and_does_not_resubmit(self):
        self.client.error = JobWaitExpired('list_photos', JOB_ID, 'dispatched')
        with self.assertRaises(JobPending) as caught:
            self.studio.photos()
        self.assertEqual(caught.exception.job_id, JOB_ID)
        self.assertEqual(caught.exception.command, 'list_photos')
        self.assertEqual([command for command, _ in self.client.calls],
                         ['probe_client', 'list_photos'])

    def test_probe_timeout_stays_a_prerequisite_error(self):
        self.client.error = JobWaitExpired('probe_client', JOB_ID, 'dispatched')
        with self.assertRaises(ProbeUnavailable) as caught:
            self.studio.photos()
        self.assertIn(JOB_ID, str(caught.exception))
        self.assertEqual([command for command, _ in self.client.calls], ['probe_client'])

    def test_resume_returns_stored_inventory_without_fresh_probe(self):
        for _ in range(2):
            result = self.studio.photos(resume_job_id=JOB_ID)
            self.assertEqual(result['photos'], INVENTORY['photos'])
            self.assertEqual(result['count'], INVENTORY['count'])
            self.assertEqual(result['job_id'], JOB_ID)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(result['basis'], 'resumed_catalog_inventory')
            self.assertEqual(result['scope'], {'target_id': 'target-one',
                                             'catalog_identity': CATALOG, 'access_mode': 'full'})
            self.assertNotIn('catalog', result)  # no fabricated live probe
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.client.reads, [JOB_ID, JOB_ID])

    def test_resume_is_one_bounded_status_read_for_nonterminal_jobs(self):
        for status in ('queued', 'dispatched', 'finalizing', 'interrupted'):
            with self.subTest(status=status):
                self.client.job = inventory_job(status)
                self.client.reads.clear()
                with self.assertRaises(JobPending) as caught:
                    self.studio.photos(resume_job_id=JOB_ID)
                self.assertEqual((caught.exception.job_id, caught.exception.status), (JOB_ID, status))
                self.assertEqual(self.client.reads, [JOB_ID])
                self.assertEqual(self.client.calls, [])

    def test_resume_reports_terminal_failure_with_original_id(self):
        self.client.job = inventory_job('failed', ok=False)
        result = self.studio.photos(resume_job_id=JOB_ID)
        self.assertEqual(result['job_id'], JOB_ID)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('authorization changed', result['error'])
        self.assertNotIn('photos', result)
        self.assertEqual(self.client.calls, [])

    def test_resume_rejects_other_command_scope_or_inventory_shape(self):
        changes = [
            ('command', 'probe_client'), ('command', 'search_photos'),
            ('command', 'export_preview'), ('job_id', 'different-job'),
            ('limit', 100), ('expected_catalog_identity', 'other-catalog'),
            ('expected_access_mode', 'safe'),
        ]
        for key, value in changes:
            with self.subTest(key=key, value=value):
                job = inventory_job()
                (job['params'] if key in job['params'] else job)[key] = value
                self.client.job = job
                with self.assertRaisesRegex(ValueError, JOB_ID):
                    self.studio.photos(resume_job_id=JOB_ID)
                self.assertEqual(self.client.calls, [])

    def test_resume_rejects_unbound_catalog_and_invalid_handles_before_get(self):
        self.client.catalog_identity = None
        with self.assertRaisesRegex(ValueError, JOB_ID):
            self.studio.photos(resume_job_id=JOB_ID)
        self.client.catalog_identity = CATALOG
        for handle in ('', '../jobs', 'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA', 3, True):
            with self.subTest(handle=handle), self.assertRaises(ValueError):
                self.studio.photos(resume_job_id=handle)
        self.assertEqual(self.client.reads, [])
        self.assertEqual(self.client.calls, [])

    def test_legacy_inventory_without_originating_target_is_not_resumable(self):
        self.client.job['params'].pop('inventory_target_id')
        with self.assertRaisesRegex(ValueError, JOB_ID + '.*no originating Target ID'):
            self.studio.photos(resume_job_id=JOB_ID)
        self.assertEqual(self.client.calls, [])

    def test_same_bridge_and_catalog_with_another_target_alias_is_rejected(self):
        one = Target('target-one', 'One', 'http://shared', catalog_identity=CATALOG)
        two = Target('target-two', 'Two', 'http://shared', catalog_identity=CATALOG)
        registry = SimpleNamespace(active=one)
        self.client.base = 'http://shared'
        self.client.token = None
        router = LrOpsRouter(registry, lambda base, token: self.client)
        studio = Studio(Path(self.tmp.name), router)
        self.assertEqual(studio.photos(resume_job_id=JOB_ID)['status'], 'completed')
        registry.active = two
        with self.assertRaisesRegex(ValueError, JOB_ID + '.*different Target'):
            studio.photos(resume_job_id=JOB_ID)
        self.assertEqual(self.client.calls, [])

    def test_unavailable_original_job_retains_id_without_repeated_get(self):
        def unavailable(job_id):
            self.client.reads.append(job_id)
            raise LrOpsError('Bridge offline')
        self.client.get_job = unavailable
        with self.assertRaises(JobPending) as caught:
            self.studio.photos(resume_job_id=JOB_ID)
        self.assertEqual(caught.exception.job_id, JOB_ID)
        self.assertEqual(caught.exception.status, 'status_unavailable')
        self.assertEqual(self.client.reads, [JOB_ID])
        self.assertEqual(self.client.calls, [])

    def test_missing_original_job_is_not_pending(self):
        def missing(job_id):
            self.client.reads.append(job_id)
            raise JobNotFound(f'Job {job_id} was not found on the current Bridge')
        self.client.get_job = missing
        with self.assertRaisesRegex(JobNotFound, JOB_ID):
            self.studio.photos(resume_job_id=JOB_ID)
        self.assertEqual(self.client.reads, [JOB_ID])
        self.assertEqual(self.client.calls, [])

    def test_full_inventory_truncation_is_not_reported_as_complete(self):
        self.client.job['result']['data'] = {'count': 100000, 'photos': [{}] * 100000}
        with self.assertRaisesRegex(ValueError, 'truncated.*' + JOB_ID):
            self.studio.photos(resume_job_id=JOB_ID)

    def test_malformed_job_results_keep_original_id_and_do_not_submit(self):
        bad_results = [None, {}, {'ok': None}, {'ok': True, 'data': None},
                       {'ok': True, 'data': {'count': 1, 'photos': []}},
                       {'ok': True, 'data': {'count': '1', 'photos': [{}]}}]
        for outcome in bad_results:
            with self.subTest(outcome=outcome):
                self.client.job = inventory_job()
                self.client.job['result'] = outcome
                with self.assertRaisesRegex(LrOpsError, JOB_ID):
                    self.studio.photos(resume_job_id=JOB_ID)
                self.assertEqual(self.client.calls, [])

    def test_initial_multistep_read_pins_target_across_registry_switch(self):
        one = Target('one', 'One', 'http://one', catalog_identity=CATALOG)
        two = Target('two', 'Two', 'http://two', catalog_identity=CATALOG)
        registry = SimpleNamespace(active=one)
        clients = {'http://one': InventoryClient(), 'http://two': InventoryClient()}
        for base, client in clients.items():
            client.base, client.token = base, None
        original_run = clients['http://one'].run
        def switch_after_probe(command, params=None):
            result = original_run(command, params)
            registry.active = two
            return result
        clients['http://one'].run = switch_after_probe
        router = LrOpsRouter(registry, lambda base, token: clients[base])
        result = Studio(Path(self.tmp.name), router).photos()
        self.assertEqual(result, {**INVENTORY, 'catalog': PROBE})
        self.assertEqual([command for command, _ in clients['http://one'].calls],
                         ['probe_client', 'list_photos'])
        self.assertEqual(clients['http://two'].calls, [])


if __name__ == '__main__':
    unittest.main()
