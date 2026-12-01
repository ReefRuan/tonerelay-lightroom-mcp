"""MCP exposes bounded recovery of one accepted full Catalog inventory."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'workbench' / 'tests'))
from test_studio_photos import InventoryClient, INVENTORY, JOB_ID, inventory_job
from workbench.lrops import JobWaitExpired
from workbench.runtime import Workbench
from workbench.state import RuntimeState
from workbench_mcp.server import McpServer, TOOLS


class StudioPhotosProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = InventoryClient()
        self.server = McpServer(Workbench(RuntimeState(Path(self.tmp.name)), self.client))

    def call(self, **args):
        return self.server.handle({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'trlr_studio_photos', 'arguments': args},
        })['result']

    def test_schema_keeps_no_arguments_and_advertises_original_job_resume(self):
        tool = next(tool for tool in TOOLS if tool['name'] == 'trlr_studio_photos')
        schema = tool['inputSchema']
        self.assertEqual(schema['required'], [])
        self.assertFalse(schema['additionalProperties'])
        self.assertIn('pattern', schema['properties']['resume_job_id'])
        self.assertIn('Probe, search and other job kinds', tool['description'])
        response = self.call()
        self.assertFalse(response['isError'], response)
        self.assertEqual(json.loads(response['content'][0]['text'])['photos'], INVENTORY['photos'])

    def test_accepted_timeout_and_pending_resume_return_original_structured_id(self):
        self.client.error = JobWaitExpired('list_photos', JOB_ID, 'dispatched')
        response = self.call()
        self.assertTrue(response['isError'])
        self.assertEqual(response['structuredContent'], {
            'job_id': JOB_ID, 'command': 'list_photos', 'status': 'dispatched'})
        original_calls = list(self.client.calls)
        self.client.job = inventory_job('queued')
        resumed = self.call(resume_job_id=JOB_ID)
        self.assertTrue(resumed['isError'])
        self.assertEqual(resumed['structuredContent'], {
            'job_id': JOB_ID, 'command': 'list_photos', 'status': 'queued'})
        self.assertEqual(self.client.calls, original_calls)
        self.assertEqual(self.client.reads, [JOB_ID])

    def test_done_and_failed_resumes_are_terminal_outcomes_without_submission(self):
        for status, ok, expected in [('done', True, 'completed'), ('failed', False, 'failed')]:
            with self.subTest(status=status):
                self.client.job = inventory_job(status, ok=ok)
                response = self.call(resume_job_id=JOB_ID)
                self.assertFalse(response['isError'], response)
                data = json.loads(response['content'][0]['text'])
                self.assertEqual((data['status'], data['job_id']), (expected, JOB_ID))
                self.assertEqual(self.client.calls, [])

    def test_probe_job_is_rejected_and_error_keeps_supplied_id(self):
        self.client.job['command'] = 'probe_client'
        response = self.call(resume_job_id=JOB_ID)
        self.assertTrue(response['isError'])
        self.assertIn(JOB_ID, response['content'][0]['text'])
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.client.reads, [JOB_ID])


if __name__ == '__main__':
    unittest.main()
