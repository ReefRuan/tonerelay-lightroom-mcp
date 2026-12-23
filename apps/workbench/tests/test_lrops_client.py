import json
import unittest
import tempfile
from io import BytesIO
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError, URLError

from workbench.lrops import (FastThumbnailUnavailable, JobNotFound, JobPending,
                            JobSubmissionUnknown, LrOpsClient, LrOpsError,
                            OutputTransferUnavailable)
from workbench.runtime import Workbench
from workbench.state import RuntimeState


class FakeClient(LrOpsClient):
    def __init__(self, status, *, result=None):
        super().__init__(base="http://fake", timeout=10)
        self.status = status
        self.result = result
        self.requests = []

    def _request(self, method, path, body=None, *, wait_ms=0):
        self.requests.append((method, path))
        if method == "POST":
            return {"job_id": "00000000-0000-4000-8000-000000000001"}
        response = {
            "status": self.status,
            "error": "bridge restarted after dispatch; result unknown",
        }
        if self.result is not None:
            response["result"] = self.result
        return response


class TestLrOpsClient(unittest.TestCase):
    def test_submit_error_preserves_the_bridge_code_and_actionable_message(self):
        client = LrOpsClient(base="http://fake", token=None)
        reply = {"error": "invalid_request", "code": "invalid_request",
                 "message": "Use expected_token from a fresh inspect", "field": "params"}
        error = HTTPError("http://fake/jobs", 400, "Bad Request", {}, BytesIO(json.dumps(reply).encode()))
        with patch("workbench.lrops.urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(LrOpsError, r"400: \[invalid_request\] Use expected_token from a fresh inspect"):
                client.run("update_xmp_sidecar")

    def test_lost_submission_reply_is_unknown_and_never_resubmitted(self):
        client = LrOpsClient(base="http://fake", token=None)
        failure = URLError(TimeoutError("timed out waiting for the response"))
        with patch("workbench.lrops.urllib.request.urlopen", side_effect=failure) as urlopen:
            with self.assertRaises(JobSubmissionUnknown) as caught:
                client.run("export_preview")
        self.assertIn("submission reply was lost", str(caught.exception))
        self.assertEqual(urlopen.call_count, 1)

    def test_http_status_response_is_not_reported_as_unknown_submission(self):
        client = LrOpsClient(base="http://fake", token=None)
        error = HTTPError("http://fake/jobs", 500, "Server Error", {}, BytesIO(b"{}"))
        with patch("workbench.lrops.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(LrOpsError) as caught:
                client.run("export_preview")
        self.assertNotIsInstance(caught.exception, JobSubmissionUnknown)
        self.assertIn("500", str(caught.exception))

    def test_submission_reply_without_a_job_id_is_unknown(self):
        client = LrOpsClient(base="http://fake", token=None)
        with patch.object(client, "_request", return_value={}) as request:
            with self.assertRaises(JobSubmissionUnknown):
                client.run("export_preview")
        self.assertEqual(request.call_args_list, [call(
            "POST", "/jobs", {"command": "export_preview", "params": {},
                              "group": client.group})])

    def test_get_job_distinguishes_authoritative_404(self):
        client = LrOpsClient(base="http://fake", token=None)
        for status, error_type in ((404, JobNotFound), (500, LrOpsError)):
            with self.subTest(status=status):
                error = HTTPError("http://fake/jobs/abc-123", status, "error", {}, BytesIO(b"{}"))
                with patch("workbench.lrops.urllib.request.urlopen", side_effect=error):
                    with self.assertRaises(error_type) as caught:
                        client.get_job("abc-123")
                self.assertIs(type(caught.exception), error_type)

    def test_wait_keeps_missing_job_distinct_from_transient_query_failure(self):
        client = FakeClient("dispatched")
        job_id = "00000000-0000-4000-8000-000000000001"
        with patch.object(client, "get_job", side_effect=JobNotFound(f"Missing {job_id}")):
            with self.assertRaisesRegex(JobNotFound, job_id):
                client.run("export_preview")
        with patch.object(client, "get_job", side_effect=TimeoutError("socket timed out")):
            with self.assertRaises(JobPending) as caught:
                client.run("export_preview")
        self.assertEqual(caught.exception.job_id, job_id)
        self.assertEqual(caught.exception.status, "status_unavailable")
        self.assertEqual(client.requests, [("POST", "/jobs"), ("POST", "/jobs")])

    def test_output_fetch_marks_only_network_and_transient_http_errors_as_retryable(self):
        client = LrOpsClient(base="http://fake", token=None)
        url = "http://fake/files/abc-123/output"
        for status, error_type in ((404, LrOpsError), (403, LrOpsError),
                                   (503, OutputTransferUnavailable), (408, OutputTransferUnavailable)):
            with self.subTest(status=status):
                error = HTTPError(url, status, "error", {}, BytesIO(b"{}"))
                with patch("workbench.lrops.urllib.request.urlopen", side_effect=error):
                    with self.assertRaises(error_type) as caught:
                        client.fetch_output("abc-123", Path("unused.jpg"))
                self.assertIs(type(caught.exception), error_type)
                if status == 404:
                    self.assertIn("Bridge output abc-123 was not found", str(caught.exception))
        with patch("workbench.lrops.urllib.request.urlopen", side_effect=TimeoutError):
            with self.assertRaises(OutputTransferUnavailable):
                client.fetch_output("abc-123", Path("unused.jpg"))

    def run_queued_with_clock(self, client, command, *, timeout=None):
        elapsed = [0.0]
        def advance(seconds):
            elapsed[0] += seconds
        with patch("workbench.lrops.time.monotonic", side_effect=lambda: elapsed[0]), \
                patch("workbench.lrops.time.sleep", side_effect=advance):
            with self.assertRaisesRegex(LrOpsError, "remains"):
                client.run(command, timeout=timeout)
        return elapsed[0]

    def test_identity_probe_uses_short_default_budget(self):
        client = FakeClient("dispatched")
        elapsed = self.run_queued_with_clock(client, "probe_client")
        self.assertGreaterEqual(elapsed, 3)
        self.assertLess(elapsed, 3.5)
        self.assertEqual(sum(method == "POST" for method, _ in client.requests), 1)

    def test_non_probe_keeps_ordinary_job_budget(self):
        elapsed = self.run_queued_with_clock(FakeClient("dispatched"), "export_photo")
        self.assertGreaterEqual(elapsed, 10)
        self.assertLess(elapsed, 10.5)

    def test_probe_preserves_explicit_and_shorter_client_budgets(self):
        elapsed = self.run_queued_with_clock(FakeClient("dispatched"), "probe_client", timeout=5)
        self.assertGreaterEqual(elapsed, 5)
        self.assertLess(elapsed, 5.5)
        client = FakeClient("dispatched")
        client.timeout = 1
        elapsed = self.run_queued_with_clock(client, "probe_client")
        self.assertGreaterEqual(elapsed, 1)
        self.assertLess(elapsed, 1.5)

    def test_selection_fails_probe_without_dispatching_selection(self):
        client = FakeClient("dispatched")
        elapsed = [0.0]
        def advance(seconds):
            elapsed[0] += seconds
        with tempfile.TemporaryDirectory() as root, \
                patch("workbench.lrops.time.monotonic", side_effect=lambda: elapsed[0]), \
                patch("workbench.lrops.time.sleep", side_effect=advance), \
                patch.object(client, "_request", wraps=client._request) as request:
            with self.assertRaisesRegex(LrOpsError, "probe_client.*remains"):
                Workbench(RuntimeState(Path(root)), client).current_selection()
            submitted = [call.args[2]["command"] for call in request.call_args_list
                         if call.args[0] == "POST"]
        self.assertEqual(submitted, ["probe_client"])
        self.assertLess(elapsed[0], 3.5)

    def test_interrupted_is_immediate_terminal_error(self):
        client = FakeClient("interrupted")
        with self.assertRaisesRegex(LrOpsError, r"remains interrupted"):
            client.run("apply_candidate")
        self.assertEqual(len(client.requests), 2)

    def test_queued_probe_has_a_separate_wait_budget_and_is_not_resubmitted(self):
        client = FakeClient('queued')
        elapsed = self.run_queued_with_clock(client, 'probe_client')
        self.assertGreaterEqual(elapsed, 120)
        self.assertLess(elapsed, 120.5)
        self.assertEqual(sum(method == 'POST' for method, _ in client.requests), 1)

    def test_callers_can_bound_queue_wait_without_resubmitting(self):
        client = FakeClient('queued')
        elapsed = [0.0]
        def advance(seconds):
            elapsed[0] += seconds
        with patch("workbench.lrops.time.monotonic", side_effect=lambda: elapsed[0]), \
                patch("workbench.lrops.time.sleep", side_effect=advance):
            with self.assertRaisesRegex(LrOpsError, "timed out.*remains queued"):
                client.run('probe_client', queue_timeout=1.0)
        self.assertGreaterEqual(elapsed[0], 1.0)
        self.assertLess(elapsed[0], 1.5)
        self.assertEqual(sum(method == 'POST' for method, _ in client.requests), 1)

    def test_invalid_queue_wait_is_rejected_before_submission(self):
        client = FakeClient('queued')
        with self.assertRaises(ValueError):
            client.run('apply_candidate', queue_timeout=-1)
        self.assertEqual(client.requests, [])

    def test_submission_callback_records_id_before_polling(self):
        client = FakeClient("done", result={"ok": True, "data": {"results": []}})
        captured = []
        def submitted(job_id):
            captured.append((job_id, list(client.requests)))
        client.run("set_photo_marks", on_submitted=submitted)
        self.assertEqual([("00000000-0000-4000-8000-000000000001", [("POST", "/jobs")])], captured)
        self.assertEqual([("POST", "/jobs"), ("GET", "/jobs/00000000-0000-4000-8000-000000000001")], client.requests)

    def test_callback_failure_does_not_poll_or_submit_again(self):
        client = FakeClient("done", result={"ok": True})
        def failed(_):
            raise OSError("journal unavailable after submission")
        with self.assertRaisesRegex(OSError, "journal unavailable"):
            client.run("set_photo_marks", on_submitted=failed)
        self.assertEqual([("POST", "/jobs")], client.requests)

    def test_job_recovery_only_reads_a_bounded_handle(self):
        client = FakeClient("done", result={"ok": True})
        self.assertEqual("done", client.get_job("abc-123")["status"])
        for job_id in ("", "../jobs", "abc?x", "a" * 129):
            with self.assertRaises(ValueError):
                client.get_job(job_id)
        self.assertEqual([("GET", "/jobs/abc-123")], client.requests)

    def test_callback_timeout_is_specific_and_never_retried(self):
        from workbench.lrops import ThumbnailCallbackTimeout
        client = FakeClient("failed", result={"ok":False, "error":"TRLR_THUMBNAIL_CALLBACK_TIMEOUT: timeout"})
        with self.assertRaises(ThumbnailCallbackTimeout):
            client.run("request_jpeg_thumbnail")
        self.assertEqual(len(client.requests), 2)

    def test_stable_thumbnail_marker_becomes_dedicated_error(self):
        client = FakeClient("failed", result={
            "ok": False,
            "error": "Commands.lua:789: TRLR_FAST_THUMBNAIL_UNAVAILABLE: "
                     "callback=notAvailable, fired=true",
        })
        with self.assertRaisesRegex(FastThumbnailUnavailable,
                                    "fast thumbnail is unavailable"):
            client.run("request_jpeg_thumbnail")

    def test_other_lightroom_failure_stays_generic(self):
        client = FakeClient("failed", result={
            "ok": False,
            "error": "Catalog authorization changed after probe",
        })
        with self.assertRaises(LrOpsError) as caught:
            client.run("request_jpeg_thumbnail")
        self.assertNotIsInstance(caught.exception, FastThumbnailUnavailable)
        self.assertIn("Catalog authorization changed", str(caught.exception))

    def test_marker_from_another_command_stays_generic(self):
        client = FakeClient("failed", result={
            "ok": False,
            "error": "TRLR_FAST_THUMBNAIL_UNAVAILABLE: quoted diagnostic",
        })
        with self.assertRaises(LrOpsError) as caught:
            client.run("probe_client")
        self.assertNotIsInstance(caught.exception, FastThumbnailUnavailable)


if __name__ == "__main__":
    unittest.main()
