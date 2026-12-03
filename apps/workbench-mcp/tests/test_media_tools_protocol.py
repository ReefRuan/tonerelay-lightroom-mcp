"""Independent export, image measurement and XMP serialization contracts."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
import tempfile
import unittest
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from workbench.runtime import Workbench  # noqa: E402
from workbench.lrops import (JobSubmissionUnknown, LrOpsError,  # noqa: E402
                            OutputTransferUnavailable)
from workbench.state import RuntimeState  # noqa: E402
from workbench_mcp.server import McpServer, TOOLS  # noqa: E402
from workbench.xmp_full import serialize_full_settings  # noqa: E402

CATALOG_IDENTITY = "catalog-md5-v1:0123456789abcdef0123456789abcdef"

def jpeg_bytes(rgb, size=(64, 48)):
    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, format="JPEG")
    return buf.getvalue()

class FakeLrOps:
    """带故障注入的桥替身。"""

    def __init__(self):
        self.settings = {"IncrementalTemperature": 5, "IncrementalTint": -3}
        self.outputs = {}
        self._next = 0
        self.export_calls = []      # 每次 export_preview 的 long_edge
        self.thumbnail_edges = []
        self.export_edge_limit = None  # 超过即失败，模拟超大原图导出
        self.export_submission_unknown = False  # 模拟 POST 已发出但回执丢失
        # Keep the default fixtures small, then let scaling regressions opt in
        # to a genuine 2048px source without changing every existing assertion.
        self.export_size = (64, 48)
        self.thumbnail_size = (64, 48)

    def reachable(self):
        return True

    def _handle(self, prefix):
        self._next += 1
        return f"{prefix}-{self._next}"

    def fetch_output(self, output_ref, destination):
        name, content = self.outputs[output_ref]
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        return destination

    def run(self, command, params=None, timeout=None):
        params = params or {}
        assert params.get("expected_access_mode") == "full"
        if command == "probe_client":
            assert "expected_catalog_identity" not in params
            return {"access_mode": "full", "catalog_identity": CATALOG_IDENTITY,
                    "catalog_id": "test.lrcat", "sandbox": False,
                    "catalog_authorized": True,
                    "capabilities": {"expected_catalog_identity": True,
                                     "expected_access_mode": True,
                                     "develop_snapshot": True}}
        assert params.get("expected_catalog_identity") == CATALOG_IDENTITY
        if command == "get_develop_state":
            return {"settings": {k: v for k, v in self.settings.items()
                                 if isinstance(v, (int, float))}}
        if command == "get_develop_snapshot":
            return {"settings": {
                **self.settings,
                "GrainAmount": 25, "GrainSize": 30,
                "ToneCurvePV2012": [0, 0, 64, 48, 255, 255],
                "SaturationAdjustmentOrange": -12,
                "ConvertToGrayscale": False,
                "WhiteBalance": "Custom",
                "ProcessVersion": "6.7",
                "HasSettings": True,  # DENY: 不应进入 XMP
                "MaskGroupBasedCorrections": [{"what": "Mask", "enabled": True}],
            }}
        if command == "export_preview":
            edge = params.get("long_edge", 2048)
            self.export_calls.append(edge)
            if self.export_submission_unknown:
                raise JobSubmissionUnknown(
                    "export_preview submission reply was lost: timed out")
            if self.export_edge_limit is not None and edge > self.export_edge_limit:
                raise LrOpsError("Export finished but the expected file is missing: /x.jpg")
            ref = self._handle("out")
            rgb = {"src": (60, 50, 40), "ref": (180, 170, 150)}.get(
                params["photo_uuid"], (120, 80, 40))
            self.outputs[ref] = (params["photo_uuid"] + ".jpg",
                                 jpeg_bytes(rgb, size=self.export_size))
            return {"output_ref": ref, "long_edge": edge, "color_space": "sRGB"}
        if command == "request_jpeg_thumbnail":
            self.thumbnail_edges.append(params["size"])
            ref = self._handle("thumb")
            self.outputs[ref] = (params["photo_uuid"] + ".jpg",
                                 jpeg_bytes((90, 60, 30), size=self.thumbnail_size))
            return {"output_ref": ref, "method": "requestJpegThumbnail",
                    "purpose": "fast", "freshness": "unverified"}
        raise AssertionError(f"unexpected command {command}")

class MediaToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = RuntimeState(Path(self.tmp.name))
        self.fake = FakeLrOps()
        self.wb = Workbench(self.store, self.fake)
        self.server = McpServer(self.wb)

    def call(self, tool, **arguments):
        resp = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": tool, "arguments": arguments}})
        result = resp["result"]
        if result["isError"]:
            raise AssertionError(result["content"][0]["text"])
        return json.loads(result["content"][0]["text"])

    def call_error(self, tool, **arguments):
        resp = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": tool, "arguments": arguments}})
        assert resp["result"]["isError"], resp
        return resp["result"]["content"][0]["text"]

    # ---- 导出 ------------------------------------------------------------------

    def test_export_live_fallback_records_actual_edge(self):
        self.fake.export_edge_limit = 2048  # 7008px 场景：>2048 必失败
        result = self.call("trlr_export_image", photo_uuid="u-big", max_edge=4096)
        self.assertEqual(result["actual_edge"], 2048)
        self.assertEqual(result["basis"], "live_export")
        self.assertIn("attempts", result)
        self.assertFalse(result["attempts"][0]["ok"])
        self.assertTrue(result["attempts"][-1]["ok"])
        self.assertEqual(self.fake.export_calls[-2:], [4096, 2048])
        self.assertEqual(len(result["sha256"]), 64)
        self.assertTrue(Path(result["export_path"]).exists())
        self.assertEqual(result["artifact_ref"]["sha256"], result["sha256"])

    def test_unknown_export_submission_does_not_retry_the_ladder(self):
        self.fake.export_submission_unknown = True
        text = self.call_error("trlr_export_image", photo_uuid="u-catalog", max_edge=1024)
        self.assertIn("submission reply was lost", text)
        self.assertEqual(self.fake.export_calls, [1024])

    def test_live_export_download_destination_is_unlocked_and_removed(self):
        destinations = []
        fetch = self.fake.fetch_output

        def check_destination(ref, destination):
            destinations.append(Path(destination))
            self.assertFalse(destination.exists())
            return fetch(ref, destination)

        with patch.object(self.fake, "fetch_output", side_effect=check_destination):
            self.call("trlr_export_image", photo_uuid="u-catalog", max_edge=1024)
        self.assertEqual(len(destinations), 1)
        self.assertFalse(destinations[0].parent.exists())

    def test_live_export_partial_downloads_are_removed_on_failure(self):
        destinations = []

        def fail_download(ref, destination):
            destinations.append(Path(destination))
            destination.write_bytes(b"partial transfer")
            raise LrOpsError("injected transfer failure")

        with patch.object(self.fake, "fetch_output", side_effect=fail_download):
            self.assertIn("injected transfer failure", self.call_error(
                "trlr_export_image", photo_uuid="u-catalog", max_edge=1024))
        self.assertEqual(len(destinations), 1)
        self.assertTrue(all(not path.parent.exists() for path in destinations))

    def test_resume_export_fetches_existing_output_without_a_probe_or_render(self):
        job_id = str(uuid.uuid4())
        self.fake.catalog_identity = CATALOG_IDENTITY
        self.fake.outputs[job_id] = ('photo.jpg', jpeg_bytes((10, 30, 50)))
        data = {'command': 'export_preview', 'status': 'done',
                'params': {'photo_uuid': 'u-catalog', 'expected_catalog_identity': CATALOG_IDENTITY,
                           'expected_access_mode': 'full', 'long_edge': 1024},
                'result': {'ok': True, 'data': {'output_ref': job_id}}}
        with patch.object(self.fake, 'get_job', create=True, return_value=data), patch.object(
                self.fake, 'run', side_effect=AssertionError('resume must not enqueue work')):
            result = self.call('trlr_export_image', photo_uuid='u-catalog', resume_job_id=job_id)
            wrong = self.call_error('trlr_export_image', photo_uuid='different', resume_job_id=job_id)
        self.assertEqual(result['basis'], 'resumed_export')
        self.assertEqual(result['actual_edge'], 1024)
        self.assertIn('does not belong', wrong)

    def test_missing_or_empty_export_is_terminal_and_transient_transfer_keeps_original_job(self):
        job_id = str(uuid.uuid4())
        self.fake.catalog_identity = CATALOG_IDENTITY
        job = {'command': 'export_preview', 'status': 'done',
               'params': {'photo_uuid': 'u-catalog', 'expected_catalog_identity': CATALOG_IDENTITY,
                          'expected_access_mode': 'full', 'long_edge': 1024},
               'result': {'ok': True, 'data': {'output_ref': job_id}}}
        for failure, message, pending in (
            (LrOpsError(f'Bridge output {job_id} was not found'), 'was not found', False),
            (None, 'returned an empty file', False),
            (OutputTransferUnavailable('socket timed out'), 'output_unavailable', True),
        ):
            with self.subTest(message=message), patch.object(
                self.fake, 'get_job', create=True, return_value=job
            ), patch.object(self.fake, 'run', side_effect=AssertionError('resume must not enqueue work')):
                self.fake.outputs[job_id] = ('photo.jpg', b'')
                original_fetch = self.fake.fetch_output
                with patch.object(self.fake, 'fetch_output', wraps=original_fetch, side_effect=failure):
                    response = self.server.handle({
                        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                        'params': {'name': 'trlr_export_image',
                                   'arguments': {'photo_uuid': 'u-catalog', 'resume_job_id': job_id}},
                    })['result']
                self.assertTrue(response['isError'])
                self.assertIn(message, response['content'][0]['text'])
                self.assertIn(job_id, response['content'][0]['text'])
                if pending:
                    self.assertEqual(response['structuredContent'], {
                        'job_id': job_id, 'command': 'export_preview', 'status': 'output_unavailable',
                    })
                else:
                    self.assertNotIn('structuredContent', response)

    def test_export_defaults_to_full_resolution(self):
        """不传 max_edge 默认全尺寸：向桥请求 long_edge=0，服务端不再缩放。"""
        self.fake.export_size = (2048, 1536)
        result = self.call("trlr_export_image", photo_uuid="u-catalog")
        self.assertIsNone(result["requested_max_edge"])
        self.assertEqual(result["basis"], "live_export")
        self.assertEqual(self.fake.export_calls[-1], 0)
        self.assertEqual(result["dimensions"], [2048, 1536])
        self.assertEqual(result["actual_edge"], 2048)
        with Image.open(result["export_path"]) as image:
            self.assertEqual(image.size, (2048, 1536))

    def test_export_jpeg_1024_scales_2048_source(self):
        """A direct catalog export preserves the requested downscale behavior."""
        self.fake.export_size = (2048, 1536)
        result = self.call("trlr_export_image", photo_uuid="u-catalog",
                           max_edge=1024, format="jpeg")
        self.assertEqual(result["basis"], "live_export")
        self.assertEqual(result["format"], "jpeg")
        self.assertEqual(result["dimensions"], [1024, 768])
        self.assertEqual(result["actual_edge"], 1024)
        self.assertTrue(result["export_path"].endswith(".jpg"))
        with Image.open(result["export_path"]) as image:
            self.assertEqual(image.size, (1024, 768))

    def test_export_preview_and_support_note_share_the_successful_render(self):
        marker = self.store.root / "support-invitation-v1"

        def call(server, name, **args):
            return server.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": args},
            })["result"]

        help_result = call(self.server, "trlr_help")
        self.assertFalse(help_result["isError"], help_result)
        self.assertIn("点个 Star", help_result["content"][0]["text"])
        self.assertEqual(help_result, call(self.server, "trlr_help"))
        self.assertFalse(marker.exists())

        failed = call(self.server, "trlr_export_image", photo_uuid="", display=True)
        self.assertTrue(failed["isError"], failed)
        self.assertNotIn("structuredContent", failed)
        self.assertFalse(marker.exists())
        implicit = call(self.server, "trlr_export_image", photo_uuid="src")
        self.assertNotIn("structuredContent", implicit)
        self.assertEqual(["text"], [block["type"] for block in implicit["content"]])
        self.assertFalse(marker.exists())

        self.fake.export_size = (1280, 960)
        internal = call(self.server, "trlr_export_image", photo_uuid="src",
                        include_preview=True, display=False)
        self.assertFalse(internal["isError"], internal)
        self.assertNotIn("structuredContent", internal)
        self.assertFalse(marker.exists())

        delivered = call(self.server, "trlr_export_image", photo_uuid="src",
                         include_preview=True, display=True)
        self.assertFalse(delivered["isError"], delivered)
        note = delivered["structuredContent"]["first_result_note"]
        self.assertIn("点个 Star", note)
        self.assertEqual({"first_result_note": note}, json.loads(delivered["content"][-1]["text"]))
        self.assertEqual("shown\n", marker.read_text(encoding="utf-8"))
        metadata = json.loads(delivered["content"][0]["text"])
        image_block = next(block for block in delivered["content"] if block["type"] == "image")
        with Image.open(metadata["export_path"]) as saved:
            self.assertEqual((1280, 960), saved.size)
        with Image.open(io.BytesIO(base64.b64decode(image_block["data"]))) as image:
            self.assertEqual((1024, 768), image.size)

        next_bridge = FakeLrOps()
        next_server = McpServer(Workbench(RuntimeState(self.store.root), next_bridge))
        another_session = call(next_server, "trlr_export_image", photo_uuid="src", display=True)
        self.assertFalse(another_session["isError"], another_session)
        self.assertNotIn("structuredContent", another_session)
        self.assertEqual(["text"], [block["type"] for block in another_session["content"]])
        self.assertEqual(help_result, call(next_server, "trlr_help"))
        self.assertEqual([0, 0, 0], self.fake.export_calls)
        self.assertEqual([0], next_bridge.export_calls)

        with tempfile.TemporaryDirectory() as tmp:
            separate_store = RuntimeState(Path(tmp))
            separate_marker = separate_store.root / marker.name
            self.assertFalse(separate_marker.exists())
            separate_server = McpServer(Workbench(separate_store, FakeLrOps()))
            first_at_separate_root = call(separate_server, "trlr_export_image",
                                          photo_uuid="src", display=True)
            self.assertFalse(first_at_separate_root["isError"], first_at_separate_root)
            self.assertEqual(note, first_at_separate_root["structuredContent"]["first_result_note"])
            self.assertEqual("shown\n", separate_marker.read_text(encoding="utf-8"))

    # ---- 统一图像测量 ------------------------------------------------------------

    def test_measure_via_photo_uuid_uses_fast_preview(self):
        self.fake.thumbnail_size = (2048, 1536)
        result = self.call("trlr_image_measure", source={"photo_uuid": "u-catalog"})
        self.assertEqual(result["source"]["kind"], "catalog_photo_fast_preview")
        self.assertEqual(result["source"]["freshness"], "unverified")
        self.assertEqual(self.fake.thumbnail_edges, [1024])
        self.assertEqual(result["analysis_edge"], 1024)
        self.assertAlmostEqual(result["metrics"]["midtone_r_minus_b"], 60, delta=2)

    def test_catalog_measurement_respects_requested_edge_and_keeps_patch_size(self):
        source = {"photo_uuid": "u-catalog"}
        self.call("trlr_image_measure", source=source, analysis_edge=512)
        self.call("trlr_image_measure", source=source, analysis_edge=4096)
        self.call("trlr_color_patch_measure", source={"photo_uuid": "u-patch"},
                  patches=[{"id": "patch", "box": [0, 0, 1, 1]}])
        self.assertEqual(self.fake.thumbnail_edges, [512, 2048, 2048])

    def test_measure_via_whitelisted_folder(self):
        class FakeFolders:
            def preview(self, **kwargs):
                assert kwargs["catalog_write"] is False
                return {"key": "k1", "method": "direct"}

            def preview_bytes(self, key):
                assert key == "k1"
                return jpeg_bytes((40, 90, 160)), "image/jpeg"

        self.wb._folders = FakeFolders()
        result = self.call("trlr_image_measure",
                           source={"root": "abcdef012345", "name": "IMG_01.JPG"})
        self.assertEqual(result["source"]["kind"], "whitelisted_folder")
        self.assertEqual(result["source"]["method"], "direct")
        self.assertAlmostEqual(result["metrics"]["midtone_r_minus_b"], -120, delta=2)

    def test_folder_measurement_uses_the_catalog_bound_client(self):
        captured = {}

        class FakeFolders:
            def preview(self, **kwargs):
                captured.update(kwargs)
                return {"key": "k1", "method": "direct"}

            def preview_bytes(self, key):
                return jpeg_bytes((40, 90, 160)), "image/jpeg"

        self.wb._folders = FakeFolders()
        self.call(
            "trlr_image_measure",
            source={
                "root": "abcdef012345",
                "name": "IMG_01.CR2",
                "catalog_write": "allow",
            },
        )
        self.assertTrue(captured["catalog_write"])
        self.assertIsNot(captured["client"], self.fake)
        self.assertIs(captured["client"].client, self.fake)

    def test_large_folder_jpeg_is_downsampled_before_measurement(self):
        class FakeFolders:
            def preview(self, **kwargs):
                return {"key": "large", "method": "direct"}

            def preview_bytes(self, key):
                return jpeg_bytes((40, 90, 160), size=(6000, 4000)), "image/jpeg"

        self.wb._folders = FakeFolders()
        for edge in (256, 1024, 1512):
            with self.subTest(edge=edge):
                result = self.call("trlr_image_measure",
                    source={"root": "abcdef012345", "name": "IMG_01.JPG"}, analysis_edge=edge)
                self.assertLessEqual(result["analysis_edge"], edge)
                self.assertAlmostEqual(result["metrics"]["midtone_r_minus_b"], -120, delta=2)

    def test_measure_via_published_episode_artifact(self):
        episode_id = str(uuid.uuid4())
        directory = self.store.root / "episodes" / episode_id
        directory.mkdir(parents=True)
        content = jpeg_bytes((30, 90, 180))
        (directory / "v0.jpg").write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        (directory / "episode.json").write_text(json.dumps({
            "reference_sha256": digest,
            "versions": [{"sha256": digest}],
        }))
        result = self.call("trlr_image_measure",
                           source={"episode_id": episode_id, "name": "v0.jpg"},
                           points=[[0.5, 0.5]], sample_radius=0)
        self.assertEqual(result["source"]["kind"], "episode_artifact")
        self.assertEqual(result["source"]["sha256"], digest)
        self.assertEqual(result["samples"][0]["pixel"], [32, 24])

    def test_measure_rejects_mixed_or_retired_addresses(self):
        for source in ({"session_id": "retired", "round": 1},
                       {"photo_uuid": "u", "episode_id": "other", "name": "v0.jpg"},
                       {"photo_uuid": "u", "session_id": "retired"},
                       {"photo_uuid": "u", "name": "v0.jpg"}):
            with self.subTest(source=source):
                self.call_error("trlr_image_measure", source=source)

    def test_export_requires_photo_and_rejects_retired_address(self):
        self.call_error("trlr_export_image")
        self.call_error("trlr_export_image", photo_uuid="u", session_id="retired")

class UnitTests(unittest.TestCase):
    """不经过 RPC 的纯函数核对。"""

    def test_xmp_serializer_skips_safely(self):
        result = serialize_full_settings({
            "Exposure2012": 0.4, "Temperature": 5200,
            "ToneCurvePV2012": [0, 0, 255, 255],
            "OddArray": [1, 2, 3],
            "MaskGroupBasedCorrections": [{"what": "Mask"}],
            "HasSettings": True,
            "bad key!": 1,
        })
        root = ET.fromstring(result["xmp"])  # 必须是合法 XML
        self.assertIsNotNone(root)
        self.assertIn('Exposure2012="0.4"', result["xmp"])
        self.assertIn('Temperature="5200"', result["xmp"])
        self.assertIn("OddArray", result["skipped_shape_keys"])
        self.assertIn("MaskGroupBasedCorrections", result["skipped_structured_keys"])
        self.assertIn("HasSettings", result["skipped_metadata_keys"])
        self.assertIn("bad key!", result["skipped_shape_keys"])

if __name__ == "__main__":
    unittest.main()
