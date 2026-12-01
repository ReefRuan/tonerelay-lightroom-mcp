"""Prepared regression cases; no tests are executed during development."""
import tempfile
import unittest
import uuid
from pathlib import Path
from lr_ops.server import JobQueue


class RecoveryReceiptTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.queue = JobQueue(self.root)
        self.request = str(uuid.uuid4())
        self.params = {'request_id': self.request, 'photo_uuid': 'copy',
                       'expected_catalog_identity': 'catalog', 'settings': {'Exposure2012': .2}}

    def test_cancel_before_submit_prevents_late_write_even_after_restart(self):
        marker = self.queue.cancel_request(self.request, 'copy', 'catalog')
        recovered = JobQueue(self.root)
        job_id = recovered.submit('apply_candidate', self.params)
        self.assertEqual(job_id, marker['marker_id'])
        self.assertEqual(recovered.get(job_id)['status'], 'failed')
        self.assertIsNone(recovered.next_queued())

    def test_cancel_queued_write_is_atomic_with_dispatch(self):
        job_id = self.queue.submit('apply_candidate', self.params)
        cancelled = self.queue.cancel_request(self.request, 'copy', 'catalog')
        self.assertTrue(cancelled['cancelled'])
        self.assertIsNone(self.queue.next_queued())
        self.assertEqual(self.queue.get(job_id)['status'], 'failed')
        self.assertEqual(self.queue.cancel_request(self.request, 'copy', 'catalog'), cancelled)

    def test_dispatched_write_cannot_be_cancelled(self):
        self.queue.submit('apply_candidate', self.params)
        job = self.queue.next_queued()
        result = self.queue.cancel_request(self.request, 'copy', 'catalog')
        self.assertFalse(result['cancelled'])
        self.assertEqual(self.queue.get(job['job_id'])['status'], 'dispatched')

    def test_duplicate_receipt_is_acknowledged_without_refinalizing(self):
        job_id = self.queue.submit('apply_candidate', self.params)
        self.queue.next_queued()
        finalized = []
        def finalize(job, payload):
            finalized.append(job['job_id'])
            return payload
        self.assertTrue(self.queue.complete(job_id, {'ok': True}, finalize, receipt='receipt-a'))
        self.assertTrue(self.queue.complete(job_id, {'ok': True}, finalize, receipt='receipt-a'))
        self.assertFalse(self.queue.complete(job_id, {'ok': True}, finalize, receipt='receipt-b'))
        self.assertEqual(finalized, [job_id])

    def test_late_result_after_restart_records_result_without_dispatch(self):
        job_id = self.queue.submit('apply_candidate', self.params)
        self.queue.next_queued()
        recovered = JobQueue(self.root)
        self.assertEqual(recovered.get(job_id)['status'], 'interrupted')
        self.assertTrue(recovered.complete(job_id, {'ok': True}, receipt='receipt-a'))
        self.assertIsNone(recovered.next_queued())

    def test_new_lightroom_instance_retires_only_its_catalogs_unresolved_dispatch(self):
        a = self.queue.submit('apply_candidate', self.params)
        b = self.queue.submit('get_selection', {})
        self.assertEqual(self.queue.next_queued(1, 'catalog-a')['job_id'], a)
        self.assertEqual(self.queue.next_queued(1, 'catalog-b')['job_id'], b)
        self.assertIsNone(self.queue.next_queued(2, 'catalog-a'))
        self.assertEqual(self.queue.get(a)['status'], 'interrupted')
        self.assertEqual(self.queue.get(b)['status'], 'dispatched')
        self.assertTrue(self.queue.complete(a, {'ok': True}, receipt='late'))

    def test_serial_poller_recovers_lost_dispatch_response_without_replaying(self):
        a = self.queue.submit('apply_candidate', self.params)
        b = self.queue.submit('get_selection', {})
        self.assertEqual(self.queue.next_queued(1, 'catalog')['job_id'], a)
        self.assertEqual(self.queue.next_queued(1, 'catalog')['job_id'], b)
        self.assertEqual(self.queue.get(a)['status'], 'interrupted')
        self.assertIsNone(self.queue.next_queued(0, 'catalog'))
        self.assertEqual(self.queue.get(b)['status'], 'dispatched')

    def test_interrupted_filesystem_finalizer_is_not_replayed_by_late_receipt(self):
        job_id = self.queue.submit('sidecar_command', {})
        self.queue.next_queued()
        def crash_during_finalize(job, payload):
            raise OSError('process interrupted after finalizing was durably recorded')
        with self.assertRaises(OSError):
            self.queue.complete(job_id, {'ok': True}, crash_during_finalize, receipt='late')
        recovered = JobQueue(self.root)
        calls = []
        def finalize(job, result):
            calls.append(job['job_id'])
            return result
        self.assertTrue(recovered.complete(job_id, {'ok': True}, finalize, receipt='late'))
        self.assertFalse(recovered.complete(job_id, {'ok': True}, finalize, receipt='different'))
        self.assertEqual(recovered.get(job_id)['status'], 'interrupted')
        self.assertEqual(calls, [])

    def test_late_prepare_result_can_finish_a_not_started_filesystem_stage(self):
        job_id = self.queue.submit('sidecar_command', {})
        self.queue.next_queued()
        recovered = JobQueue(self.root)
        calls = []
        def finalize(job, result):
            calls.append(job['job_id'])
            return result
        self.assertTrue(recovered.complete(job_id, {'ok': True}, finalize, receipt='late'))
        self.assertTrue(recovered.complete(job_id, {'ok': True}, finalize, receipt='late'))
        self.assertEqual(calls, [job_id])

    def test_fair_groups_alternate_while_preserving_each_groups_order(self):
        a1 = self.queue.submit('read', {}, group='a')
        a2 = self.queue.submit('read', {}, group='a')
        b1 = self.queue.submit('read', {}, group='b')
        order = [self.queue.next_queued()['job_id'] for _ in range(3)]
        self.assertEqual(order, [a1, b1, a2])
