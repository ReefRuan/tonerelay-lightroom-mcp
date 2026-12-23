"""Tests for the lr-ops service using a fake plugin over real HTTP."""

import json
import importlib.util
import os
import threading
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from lr_ops import server as server_mod


def http(method, port, path, body=None, headers=None):
    data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method
    )
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw.decode()) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, (json.loads(raw.decode()) if raw else None)


class ServerTestBase(unittest.TestCase):
    port = 0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_log_dir = server_mod.LOG_DIR
        server_mod.LOG_DIR = Path(self.tmp.name) / "lr-ops"
        self.queue = server_mod.JobQueue(log_dir=Path(self.tmp.name))
        self.server = server_mod.make_server(
            queue=self.queue, port=0,
            staging=server_mod.Staging(Path(self.tmp.name) / "staging"))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        server_mod.LOG_DIR = self._old_log_dir
        self.tmp.cleanup()

    def call(self, method, path, body=None, headers=None):
        return http(method, self.port, path, body, headers)


class TestJobFlow(ServerTestBase):
    def test_raw_handoff_requires_local_standalone_job(self):
        req = {"command":"get_develop_snapshot","params":{"photo_uuid":"p","raw_handoff":True}}
        with mock.patch.object(server_mod,"is_loopback",return_value=False):
            self.assertEqual(self.call("POST","/jobs",req)[0],400)
        self.assertEqual(self.call("POST","/jobs",{"command":"command_batch",
                                                   "params":{"commands":[req]}})[0],400)
        self.assertEqual(self.queue.queued_count(),0)
        self.assertLess(self.call("POST","/jobs",req)[0],300)

    port = 0

    def test_health(self):
        status, body = self.call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["source_sha256"], server_mod.SOURCE_SHA256)
        self.assertRegex(body["source_sha256"], r"^[0-9a-f]{64}$")
        script = Path(__file__).parents[3] / "plugins/tonerelay-lightroom/scripts/tonerelay_bootstrap_macos.py"
        spec = importlib.util.spec_from_file_location("health_bootstrap", script)
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        package = Path(server_mod.__file__).resolve().parent
        self.assertEqual(body["source_sha256"], bootstrap.bridge_source_fingerprint(package))
        version = Path(self.tmp.name) / "version"
        service_root = version / "source/services"
        service_root.mkdir(parents=True)
        (service_root / "lr-ops").symlink_to(package.parent, target_is_directory=True)
        with mock.patch.dict(os.environ, {"LROPS_BASE": f"http://127.0.0.1:{self.port}"}):
            result = bootstrap.bridge_build_status(version)
        self.assertTrue(result["matches_active_source"])

    def test_health_fingerprint_stays_at_startup_value(self):
        with mock.patch.object(server_mod, "source_fingerprint", return_value="changed-on-disk"):
            _, body = self.call("GET", "/health")
        self.assertEqual(body["source_sha256"], server_mod.SOURCE_SHA256)

    def test_idle_poll_wakes_without_claiming_and_stale_epoch_cannot_consume(self):
        catalog = 'catalog-md5-v1:' + 'a'*32
        headers = {'X-ToneRelay-Poller-Catalog': catalog, 'X-ToneRelay-Poller-Epoch':'1',
                   'X-ToneRelay-Wake':'1'}
        waiting = threading.Event()
        original = self.queue._ready.wait
        def wait(timeout):
            waiting.set()
            return original(timeout)
        results = []
        with mock.patch.object(self.queue._ready, "wait", side_effect=wait):
            t = threading.Thread(target=lambda: results.append(self.call('GET','/jobs/next',headers=headers)))
            t.start()
            self.assertTrue(waiting.wait(2))
            uid = self.queue.submit('probe_client', {})
            t.join(2)
        self.assertEqual(results, [(200, {'poll_again':True})])
        self.assertEqual(self.queue.get(uid)['status'], 'queued')
        # A new generation may replace the poller between wake and claim.
        self.assertEqual(self.queue.next_queued(2, catalog)['job_id'], uid)
        self.assertEqual(self.call('GET', '/jobs/next', headers=headers), (200,None))
        self.assertEqual(self.queue.get(uid)['status'], 'dispatched')

    def test_wait_for_result_wakes_only_after_persisted_receipt(self):
        uid = self.queue.submit('probe_client', {})
        waiting = threading.Event()
        original = self.queue._settled.wait
        def wait(timeout):
            waiting.set()
            return original(timeout)
        results = []
        with mock.patch.object(self.queue._settled, 'wait', side_effect=wait):
            t = threading.Thread(target=lambda: results.append(self.call(
                'GET', '/jobs/'+uid, headers={'X-ToneRelay-Wait-Ms':'999'})))
            t.start()
            self.assertTrue(waiting.wait(2))
            self.assertEqual(self.queue.next_queued()['job_id'],uid)
            self.assertTrue(self.queue.complete(uid, {'ok':True, 'data':{'n':1}}))
            t.join(2)
        self.assertEqual(results, [(200,self.queue.get(uid))])
        self.assertEqual(results[0][1]['status'],'done')
        self.assertEqual(self.queue.get('missing',wait_ms=250),None)

    def test_wait_header_is_bounded_and_legacy_status_reads_are_immediate(self):
        uid = self.queue.submit('probe_client', {})
        with mock.patch.object(self.queue._settled, 'wait_for', return_value=False) as wait:
            for value in (None,'-1','garbage','9999999999999'):
                hdr = {} if value is None else {'X-ToneRelay-Wait-Ms':value}
                self.assertEqual(self.call('GET','/jobs/'+uid,headers=hdr)[1]['status'],'queued')
            wait.assert_not_called()
            self.call('GET','/jobs/'+uid,headers={'X-ToneRelay-Wait-Ms':'999'})
            self.assertEqual(wait.call_args.kwargs['timeout'],0.25)

    def test_submit_poll_complete_cycle(self):
        # Local tool submits a job.
        status, body = self.call("POST", "/jobs", {
            "command": "probe_client", "params": {},
        })
        self.assertEqual(status, 200)
        job_id = body["job_id"]

        # Fake plugin picks it up.
        status, job = self.call("GET", "/jobs/next")
        self.assertEqual(status, 200)
        self.assertEqual(job["job_id"], job_id)
        self.assertEqual(job["command"], "probe_client")

        # Queue is now empty for polling.
        status, job = self.call("GET", "/jobs/next")
        self.assertEqual(status, 200)
        self.assertIsNone(job)

        # Fake plugin posts the result.
        status, _ = self.call("POST", f"/jobs/{job_id}/result", {
            "ok": True, "data": {"lr_version": "15.2.1"},
        })
        self.assertEqual(status, 200)

        # Local tool reads the finished job.
        status, job = self.call("GET", f"/jobs/{job_id}")
        self.assertEqual(status, 200)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["result"]["data"]["lr_version"], "15.2.1")

    def test_json_routes_reject_non_objects_without_changing_jobs(self):
        job_id = self.call("POST", "/jobs", {"command": "probe_client"})[1]["job_id"]
        self.call("GET", "/jobs/next")
        routes = ("/jobs", f"/jobs/{job_id}/result",
                  "/requests/00000000-0000-4000-8000-000000000001/cancel")
        for route in routes:
            for invalid, received in (([], "array"), (False, "boolean"), ("text", "string"), (b"null", "null")):
                with self.subTest(route=route, invalid=invalid):
                    status, error = self.call("POST", route, invalid)
                    self.assertEqual(status, 400)
                    self.assertEqual(error["code"], "invalid_body_type")
                    self.assertEqual(error["expected"], "a JSON object")
                    self.assertEqual(error["received"], received)
        for route, body, field, received in (
            ("/jobs", {}, "command", "missing"),
            ("/jobs", {"command": ""}, "command", "empty string"),
            ("/jobs", {"command": "probe_client", "params": []}, "params", "array"),
            ("/jobs", {"command": "probe_client", "group": 42}, "group", "number"),
            (f"/jobs/{job_id}/result", {"ok": "true"}, "ok", "string"),
            (f"/jobs/{job_id}/result", {"ok": True, "data": []}, "data", "array"),
            (routes[2], {"photo_uuid": "a"}, "catalog_identity", "missing"),
        ):
            with self.subTest(route=route, field=field):
                status, error = self.call("POST", route, body)
                self.assertEqual(status, 400)
                self.assertEqual(error["code"], "missing_field" if received == "missing" else "invalid_field")
                self.assertEqual(error["field"], field)
                self.assertEqual(error["received"], received)
                self.assertIn(field, error["error"])
        self.assertEqual(self.queue.queued_count(), 0)
        self.assertEqual(self.queue.get(job_id)["status"], "dispatched")
        self.assertEqual(self.call("POST", f"/jobs/{job_id}/result", {"ok": True, "data": {}})[0], 200)

    def test_json_error_details_identify_fault_without_echoing_input(self):
        for data, code, position in (
            (b"", "empty_body", {}),
            (b'{"private":"DO_NOT_ECHO",\n"params":?}', "invalid_json", {"line": 2, "column": 10}),
            (b'secret\xff', "invalid_utf8", {"byte": 7}),
            (b'{"params":{"value":NaN}}', "invalid_json", {}),
        ):
            with self.subTest(code=code, position=position):
                status, error = self.call("POST", "/jobs", data)
                self.assertEqual(status, 400)
                self.assertEqual(error["code"], code)
                self.assertEqual({key: error[key] for key in position}, position)
                self.assertNotIn("DO_NOT_ECHO", str(error))
                self.assertNotIn("secret", str(error))
        status, error = self.call("POST", "/jobs", b"{}", {"Content-Length": "-1"})
        self.assertEqual(status, 400)
        self.assertEqual(error["code"], "invalid_content_length")
        self.assertEqual(error["field"], "Content-Length")
        self.assertEqual(self.queue.queued_count(), 0)

    def test_nested_command_validation_has_actionable_details(self):
        status, error = self.call("POST", "/jobs", {"command": "command_batch", "params": {
            "commands": [{"command": "probe_client"}, {"command": "probe_client", "params": []}],
        }})
        self.assertEqual(status, 400)
        self.assertEqual(error["field"], "params.commands[1].params")
        self.assertEqual(error["received"], "array")
        for command, code in (("native_mask", "invalid_command_params"),
                              ("update_xmp_sidecar", "invalid_request")):
            status, error = self.call("POST", "/jobs", {
                "command": command, "params": {"photo_uuid": "copy", "action": []},
            })
            self.assertEqual(status, 400)
            self.assertEqual(error["code"], code)
            self.assertIn("action", error.get("message", error["error"]))
        self.assertEqual(self.queue.queued_count(), 0)

    def test_failed_result_marks_job_failed(self):
        _, body = self.call("POST", "/jobs", {"command": "apply_candidate", "params": {}})
        job_id = body["job_id"]
        self.call("GET", "/jobs/next")
        self.call("POST", f"/jobs/{job_id}/result", {"ok": False, "error": "not sandbox"})
        _, job = self.call("GET", f"/jobs/{job_id}")
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["result"]["error"], "not sandbox")

    def test_result_for_unknown_job_rejected(self):
        status, _ = self.call("POST", "/jobs/nope/result", {"ok": True})
        self.assertEqual(status, 409)

    def test_duplicate_completion_receipt_is_idempotent(self):
        _, body = self.call("POST", "/jobs", {"command": "probe_client", "params": {}})
        job_id = body["job_id"]
        self.call("GET", "/jobs/next")
        self.call("POST", f"/jobs/{job_id}/result", {"ok": True, "data": {}})
        status, result = self.call("POST", f"/jobs/{job_id}/result", {"ok": True, "data": {}})
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])

    def test_invalid_job_payload_rejected(self):
        status, _ = self.call("POST", "/jobs", {"params": {}})
        self.assertEqual(status, 400)


class TestJobRecovery(unittest.TestCase):
    def test_dispatched_job_becomes_interrupted_without_replay(self):
        with tempfile.TemporaryDirectory() as root:
            first = server_mod.JobQueue(log_dir=Path(root))
            dispatched = first.submit("apply_candidate", {"Exposure2012": 1})
            queued = first.submit("probe_client", {})
            self.assertEqual(first.next_queued()["job_id"], dispatched)

            recovered = server_mod.JobQueue(log_dir=Path(root))
            self.assertEqual(recovered.get(queued)["status"], "queued")
            self.assertEqual(recovered.get(dispatched)["status"], "interrupted")
            self.assertEqual(recovered.next_queued()["job_id"], queued)

    def test_completed_job_is_available_after_restart(self):
        with tempfile.TemporaryDirectory() as root:
            first = server_mod.JobQueue(log_dir=Path(root))
            job_id = first.submit("probe_client", {})
            first.next_queued()
            first.complete(job_id, {"ok": True, "data": {"sandbox": True}})
            recovered = server_mod.JobQueue(log_dir=Path(root))
            row = recovered.get(job_id)
            self.assertEqual(row["status"], "done")
            self.assertEqual(row["result"]["data"]["sandbox"], True)

    def test_result_for_queued_job_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            queue = server_mod.JobQueue(log_dir=Path(root))
            job_id = queue.submit("probe_client", {})
            self.assertFalse(queue.complete(job_id, {"ok": True, "data": {}}))
            self.assertEqual(queue.get(job_id)["status"], "queued")

    def test_dispatch_persistence_failure_does_not_allow_replay(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            first = server_mod.JobQueue(log_dir=path)
            job_id = first.submit("apply_candidate", {})
            first._append_log = lambda job: (_ for _ in ()).throw(
                server_mod.QueuePersistenceError("disk busy"))
            with self.assertRaises(server_mod.QueuePersistenceError):
                first.next_queued()
            recovered = server_mod.JobQueue(log_dir=path)
            self.assertEqual(recovered.get(job_id)["status"], "queued")

    def test_corrupt_journal_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            journal = Path(root) / "jobs.jsonl"
            journal.write_text(
                '{"job_id":"old","status":"queued"}\n{"job_id":',
                encoding="utf-8")
            with self.assertRaises(server_mod.QueuePersistenceError):
                server_mod.JobQueue(log_dir=Path(root))

    def test_submit_persistence_failure_does_not_queue_in_memory(self):
        with tempfile.TemporaryDirectory() as root:
            blocked = Path(root) / "file"
            blocked.write_text("x", encoding="utf-8")
            queue = server_mod.JobQueue(log_dir=blocked / "child")
            with self.assertRaises(server_mod.QueuePersistenceError):
                queue.submit("probe_client", {})
            self.assertEqual(queue.queued_count(), 0)

    def test_complete_persistence_failure_keeps_dispatched(self):
        with tempfile.TemporaryDirectory() as root:
            queue = server_mod.JobQueue(log_dir=Path(root))
            job_id = queue.submit("probe_client", {})
            queue.next_queued()
            queue._append_log = lambda job: (_ for _ in ()).throw(
                server_mod.QueuePersistenceError("disk busy"))
            with self.assertRaises(server_mod.QueuePersistenceError):
                queue.complete(job_id, {"ok": True, "data": {}})
            self.assertEqual(queue.get(job_id)["status"], "dispatched")

    def test_os_fsync_failure_is_persistence_failure(self):
        with tempfile.TemporaryDirectory() as root:
            queue = server_mod.JobQueue(log_dir=Path(root))
            with mock.patch.object(server_mod.os, "fsync", side_effect=OSError("disk busy")):
                with self.assertRaises(server_mod.QueuePersistenceError):
                    queue.submit("probe_client", {})
            self.assertEqual(queue.queued_count(), 0)

    def test_dispatch_persistence_failure_returns_503_without_job(self):
        with tempfile.TemporaryDirectory() as root:
            queue = server_mod.JobQueue(log_dir=Path(root))
            server = server_mod.make_server(queue=queue, port=0,
                                            staging=server_mod.Staging(Path(root) / "staging"))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                job_id = queue.submit("probe_client", {})
                queue._append_log = lambda job: (_ for _ in ()).throw(
                    server_mod.QueuePersistenceError("disk busy"))
                status, body = http("GET", port, "/jobs/next")
                self.assertEqual(status, 503)
                self.assertNotIn("command", body)
                self.assertEqual(queue.get(job_id)["status"], "queued")
            finally:
                server.shutdown()
                server.server_close()

    def test_journal_without_final_newline_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            journal = Path(root) / "jobs.jsonl"
            journal.write_text('{"job_id":"old","status":"queued"}', encoding="utf-8")
            with self.assertRaises(server_mod.QueuePersistenceError):
                server_mod.JobQueue(log_dir=Path(root))


class TestStagingSweep(ServerTestBase):
    """Abandoned staging must actually be reclaimed.

    A TTL constant and a ``prune()`` method are not a lifecycle: without a
    caller, staged exports accumulate forever. Submitting a job is the one
    moment a caller is provably active, so the sweep rides along there.
    """

    port = 0

    def setUp(self):
        import tempfile
        from pathlib import Path

        from lr_ops.staging import Staging

        self.tmp = tempfile.TemporaryDirectory()
        self._old_log_dir = server_mod.LOG_DIR
        server_mod.LOG_DIR = Path(self.tmp.name) / "lr-ops"
        self.stage_root = Path(self.tmp.name)
        self.staging = Staging(self.stage_root, max_age_sec=10 ** 9)
        self.queue = server_mod.JobQueue(log_dir=Path(self.tmp.name) / "queue")
        self.server = server_mod.make_server(
            queue=self.queue, port=0, staging=self.staging)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        server_mod.LOG_DIR = self._old_log_dir
        self.tmp.cleanup()

    def test_submitting_a_job_sweeps_expired_staging(self):
        old = self.staging.create_stage()
        os.utime(self.stage_root / old, (0, 0))

        status, _ = self.call("POST", "/jobs", {"command": "probe_client", "params": {}})
        self.assertEqual(status, 200)
        self.assertFalse((self.stage_root / old).exists(),
                         "an abandoned stage should have been swept on submit")

    def test_a_failed_sweep_still_accepts_the_command(self):
        """Reclaiming garbage must never be able to refuse a real command."""
        def boom(now=None):
            raise OSError("disk busy")

        self.staging.prune = boom
        status, body = self.call("POST", "/jobs", {"command": "probe_client", "params": {}})
        self.assertEqual(status, 200)
        self.assertIn("job_id", body)


class TestAuth(ServerTestBase):
    port = 0

    TOKEN = "".join(("test", "-", "token"))
    AUTH = {"X-LR-XMP-Token": "test-token"}

    def setUp(self):
        os.environ["LR_XMP_MIMIC_LOCAL_TOKEN"] = self.TOKEN
        super().setUp()

    def tearDown(self):
        super().tearDown()
        os.environ.pop("LR_XMP_MIMIC_LOCAL_TOKEN", None)

    def _rebuild(self):
        """Rebuild a server whose closure captured the token from the env."""
        self.server.shutdown()
        self.server.server_close()
        self.server = server_mod.make_server(
            queue=server_mod.JobQueue(log_dir=Path(self.tmp.name)), port=self.port)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def test_plugin_endpoints_require_token_when_configured(self):
        self._rebuild()

        status, _ = self.call("GET", "/jobs/next")
        self.assertEqual(status, 403)
        status, _ = self.call("GET", "/jobs/next", headers=self.AUTH)
        self.assertEqual(status, 200)

    def test_command_submission_requires_token_when_configured(self):
        """POST /jobs used to be unguarded.

        Guarding only the plugin endpoints left command submission open, so any
        host that could reach the port could drive Lightroom. That matters the
        moment the service is bound to a LAN address, which is exactly what a
        workbench on another machine needs.
        """
        self._rebuild()
        payload = {"command": "probe_client", "params": {}}

        status, _ = self.call("POST", "/jobs", payload)
        self.assertEqual(status, 403)

        status, body = self.call("POST", "/jobs", payload, headers=self.AUTH)
        self.assertEqual(status, 200)
        self.assertIn("job_id", body)

    def test_log_and_echo_require_token_when_configured(self):
        """The plugin ships its log lines to POST /log, so this path is live.

        Bridge.lua must therefore send the token there too -- see
        plugins/lightroom/tests/token-log-test.lua for the plugin-side half.
        """
        self._rebuild()

        status, _ = self.call("POST", "/log", {})
        self.assertEqual(status, 403)
        status, _ = self.call("POST", "/echo", {"x": 1})
        self.assertEqual(status, 403)

    def test_only_health_stays_open_when_configured(self):
        """Only the health probe is anonymous once a token is configured."""
        self._rebuild()

        status, _ = self.call("GET", "/health")
        self.assertEqual(status, 200)
        status, _ = self.call("GET", "/bridge/identity")
        self.assertEqual(status, 403)
        status, _ = self.call("GET", "/bridge/identity", headers=self.AUTH)
        self.assertEqual(status, 200)

        status, body = self.call("POST", "/jobs", {"command": "probe_client", "params": {}}, headers=self.AUTH)
        job_id = body["job_id"]
        status, _ = self.call("GET", f"/jobs/{job_id}")
        self.assertEqual(status, 403)
        status, _ = self.call("GET", f"/jobs/{job_id}", headers=self.AUTH)
        self.assertEqual(status, 200)

    def test_wrong_token_rejected(self):
        self._rebuild()
        status, _ = self.call(
            "POST", "/jobs", {"command": "probe_client", "params": {}},
            headers={"X-LR-XMP-Token": "not-the-token"},
        )
        self.assertEqual(status, 403)

    def test_open_when_no_token_configured(self):
        """Same-machine development must keep working with no configuration."""
        os.environ.pop("LR_XMP_MIMIC_LOCAL_TOKEN", None)
        self._rebuild()
        status, _ = self.call("POST", "/jobs", {"command": "probe_client", "params": {}})
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
