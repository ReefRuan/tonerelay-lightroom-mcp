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
            return {"output_ref": ref, "long_edge": edge, "color_space": "sRGB",
                    "handoff": params.get("handoff"), "photo": {"uuid": params["photo_uuid"]}}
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

    def test_cached_client_uses_fixed_routes_without_rediscovery(self):
        from workbench_mcp.server import TOOLS, ENTRYPOINTS
        self.server.handle({"jsonrpc":"2.0","id":2,"method":"initialize","params":{
            "protocolVersion":"2024-11-05","clientInfo":{"name":"basic","version":"1"},
            "capabilities":{}}})
        listed = self.server.handle({"jsonrpc":"2.0","id":3,"method":"tools/list"})["result"]["tools"]
        self.assertEqual({t["name"] for t in listed}, ENTRYPOINTS)
        self.assertLess(len(json.dumps(listed).encode()), 6144)
        routes = self.call("trlr_help", query="")["routes"]
        for route in ("trlr_read", "trlr_write"):
            schema = next(t for t in listed if t["name"] == route)["inputSchema"]
            self.assertEqual(set(schema["properties"]["tool"]["enum"]),
                             {t["name"] for t in TOOLS if t["name"] not in ENTRYPOINTS and routes[t["name"]] == route})
        name = "trlr_get_photo_preview"
        self.assertNotIn(name, ENTRYPOINTS)
        self.assertEqual(self.call("trlr_help", describe=[name])["routes"][name], "trlr_read")
        self.fake.export_size = (1400, 1100)
        result = self.server.call_tool("trlr_read", {"tool":name, "arguments":{
            "photo_uuid":"copy", "pixel_crop":[10,20,1200,900], "display":False}})
        self.assertEqual([c["type"] for c in result["content"]].count("image"), 1)
        self.server.call_tool("trlr_write", {"tool":"trlr_set_presentation_config",
                  "arguments":{"codex_preview_max_edge":320}})
        self.assertEqual(self.wb.presentation.get()["codex_preview_max_edge"],320)
        self.assertEqual(self.server.focus, ENTRYPOINTS)
        for bad in ({"tool":"trlr_write","arguments":{}}, {"tool":"trlr_apply_settings","arguments":{}},
                    {"tool":name,"arguments":{"unknown_option":True}}, {"tool":"typo","arguments":{}},
                    {"tool":"trlr_refresh_mcp","arguments":{}}, {"tool":name,"arguments":[]}):
            with self.assertRaises(ValueError):
                self.server.call_tool("trlr_read", bad)

    def test_bad_develop_request_identifies_field_before_dispatch(self):
        error = self.call_error("trlr_apply_settings", **{
            "photo_uuid": "copy", "settings": {"Exposure2012": 0.25},
            "expected_settings_token": "a" * 64, "request_id": "warm-01"})
        self.assertIn("request_id must be a lowercase UUID", error)

    def test_package_bundle_with_cached_tools(self):
        from workbench_mcp.server import TOOLS, WORKFLOWS, ENTRYPOINTS, route_for
        self.server.focus = set(ENTRYPOINTS)
        keys = ["browse", "culling", "develop"]
        data = self.call("trlr_help", packages=keys)
        self.assertLess(len(json.dumps(data, ensure_ascii=False).encode()), 12000)
        self.assertEqual(list(data["packages"]), keys)
        self.assertIn("marks.marks_token", data["packages"]["culling"])
        self.assertEqual(data["parameters"]["unknown"], [])
        self.assertEqual(data["operations"]["trlr_apply_settings"]["route"], "trlr_write")
        self.assertIn("expected_settings_token*", data["operations"]["trlr_apply_settings"]["fields"])
        all_data = self.call("trlr_help", packages=list(WORKFLOWS))
        self.assertLess(len(json.dumps(all_data, ensure_ascii=False).encode()), 20000)
        self.assertIn("lowercase UUID", data["operations"]["trlr_apply_settings"]["fields"]["request_id*"])
        self.assertEqual(data["operations"]["trlr_set_photo_marks"]["fields"]["request_id*"], "string")
        self.assertEqual(data["examples"]["culling"]["arguments"]["items"][0]["patch"]["flag"], "pick")
        self.assertIn("size 和 force", data["packages"]["browse"])
        self.assertIn("flow 1–100", all_data["packages"]["mask"])
        for name, entry in all_data["operations"].items():
            spec = next(t["inputSchema"] for t in TOOLS if t["name"] == name)
            self.assertEqual({k.rstrip("*") for k in entry["fields"]}, set(spec["properties"]))
            self.assertEqual(entry["route"], route_for(name))
        for key, example in all_data["examples"].items():
            spec = next(t["inputSchema"] for t in TOOLS if t["name"] == example["tool"])
            self.assertTrue(set(spec.get("required", ())) <= example["arguments"].keys())
            self.assertTrue(example["arguments"].keys() <= spec["properties"].keys())
        for bad in [[], ["develop"] * 2, ["missing"], [1], "browse"]:
            self.call_error("trlr_help", packages=bad)
        self.call_error("trlr_help", packages=keys, focus=[])
        self.assertEqual(self.server.focus, ENTRYPOINTS)

    def test_batch_parameters_compact_read(self):
        from workbench_mcp.server import TOOLS
        tool = "trlr_parameter_reference"
        spec = next(t["inputSchema"] for t in TOOLS if t["name"] == tool)
        self.assertIn("identifiers", spec["properties"])
        args = {"identifiers":["Shadows2012","missing","Exposure2012"]}
        r = self.server.call_tool("trlr_read", {"tool":tool,"arguments":args})
        batch = json.loads(r["content"][0]["text"])
        self.assertEqual(batch["unknown"],["missing"])
        self.assertEqual([row["id"] for row in batch["items"]],["Shadows2012","Exposure2012"])
        for row in batch["items"]:
            single = self.call(tool, identifier=row["id"])["items"][0]
            self.assertEqual(row, {k:single[k] for k in row})
        for bad in [[], ["x","x"], "x", [False], [" "], [str(i) for i in range(65)]]:
            self.call_error(tool, identifiers=bad)
        self.call_error(tool, identifier="x", **args)
        self.call_error(tool, query="x", **args)

    def test_discovery_focus(self):
        self.server.handle({"jsonrpc":"2.0","id":2,"method":"initialize","params":{
            "protocolVersion":"2024-11-05","clientInfo":{"name":"qa","version":"1"},
            "capabilities":{"experimental":{"tonerelay.progressive":True}}}})
        self.assertIn("trlr_health",self.server.focus)
        self.assertIn("trlr_native_mask", self.call("trlr_help", query="mask")["matches"])
        self.call("trlr_help", focus=["trlr_native_mask"])
        listed = self.server.handle({"jsonrpc":"2.0","id":3,"method":"tools/list"})
        self.assertEqual(len(listed["result"]["tools"]), 3)
        self.assertEqual(self.call("trlr_help", describe=["trlr_native_mask"])["schemas"][0]["name"], "trlr_native_mask")
        self.call_error("trlr_help", focus=["typo"])
        self.call("trlr_help", focus=[])
        self.assertFalse(self.server.focus)

    def test_crop_default_and_explicit_edges(self):
        self.fake.export_size = (1400, 1100)
        args = dict(photo_uuid="copy", pixel_crop=[10,20,1200,900], display=False)
        for options, size in [({}, [1024,768]), ({"preview_max_edge":800}, [800,600]),
                              ({"max_edge":640}, [640,480]), ({}, [1024,768])]:
            result = self.call("trlr_get_photo_preview", **args, **options)
            self.assertEqual(result["delivered_image"]["dimensions"], size)
        self.call("trlr_set_presentation_config", codex_preview_max_edge=320)
        result = self.call("trlr_get_photo_preview", **args)
        self.assertEqual(result["delivered_image"]["dimensions"], [320,240])

    def test_native_pixel_crop(self):
        record = self.call("trlr_get_photo_preview", photo_uuid="copy", pixel_crop=[5,3,20,25], display=False)
        self.assertEqual(record["delivered_image"]["dimensions"], [20,25])
        self.assertEqual(self.fake.export_calls, [0])
        for crop in ([0,0,1,0], [0,0,True,2], [50,0,20,2]):
            self.call_error("trlr_get_photo_preview", photo_uuid="copy", pixel_crop=crop)

    def test_reopen_verified_file(self):
        args = dict(photo_uuid="copy", handoff="jpeg100", open_in_photoshop=True)
        with patch("workbench_mcp.media_tools._open_photoshop", return_value="open_failed") as launch:
            rec = self.call("trlr_export_image", **args)
            args["reopen_id"] = rec["reopen_id"]
            reuse = self.call("trlr_export_image", **dict(args, open_in_photoshop=False))
            self.assertEqual(reuse["editor_status"], "file_only")
            self.assertEqual(reuse["export_path"], rec["export_path"])
            self.assertTrue(reuse["catalog_identity"])
            self.call_error("trlr_export_image", **dict(args, photo_uuid="other"))
            retry = self.call("trlr_export_image", **args)
            self.assertEqual(rec["export_path"], retry["export_path"])
            Path(rec["export_path"]).write_bytes(b"changed")
            self.call_error("trlr_export_image", **args)
            self.assertEqual(launch.call_count, 2)
            self.assertEqual(self.fake.export_calls, [0])

    def test_external_jpeg_preserves_bytes_and_limits_only_preview(self):
        with patch('workbench_mcp.media_tools._open_photoshop', return_value='open_failed') as opener:
            with patch.object(self.fake, 'run', wraps=self.fake.run) as run:
                raw = self.server.call_tool("trlr_export_image", dict(
                    photo_uuid="copy", handoff="jpeg100", open_in_photoshop=True,
                    preview_max_edge=24, include_preview=True, display=False))
            record = json.loads(raw["content"][0]["text"])
            self.assertEqual(record["editor_status"], "open_failed")
            self.assertEqual(record["dimensions"], [64, 48])
            self.assertEqual(record["delivered_image"]["dimensions"], [24, 18])
            self.assertEqual(self.fake.export_calls, [0])
            self.assertEqual(run.call_args.args[1]["handoff"], "jpeg100")
            saved = Path(record["export_path"])
            opener.assert_called_once_with(saved)
            self.assertEqual(saved.read_bytes(), self.fake.outputs[record["job_id"]][1])

    def test_external_export_validates_before_dispatch(self):
        for args in ({"open_in_photoshop": True}, {"handoff": "bad"},
                     {"handoff": "jpeg100", "max_edge": 64},
                     {"handoff": "jpeg100", "open_in_photoshop": 1},
                     {"handoff": "tiff16", "quality": 80}):
            self.call_error("trlr_export_image", photo_uuid="copy", **args)
        self.assertEqual(self.fake.export_calls, [])

    def test_external_tiff_resume_without_rerender_or_downconversion(self):
        # Minimal little-endian, uncompressed RGB16 TIFF with one strip.
        import struct
        offset = 8 + 2 + 10 * 12 + 4
        tags = [(256, 4, 1, 2), (257, 4, 1, 1), (258, 3, 3, offset),
                (259, 3, 1, 1), (262, 3, 1, 2), (273, 4, 1, offset + 6),
                (277, 3, 1, 3), (278, 4, 1, 1), (279, 4, 1, 12), (284, 3, 1, 1)]
        pixels = (b"II" + struct.pack("<HIH", 42, 8, len(tags))
                  + b"".join(struct.pack("<HHII", *tag) for tag in tags)
                  + struct.pack("<IHHH6H", 0, 16, 16, 16, 1, 2, 3, 255, 256, 65535))
        job_id = str(uuid.uuid4())
        self.fake.catalog_identity = CATALOG_IDENTITY
        self.fake.outputs[job_id] = ("photo.tif", pixels)
        meta = dict(output_ref=job_id, photo={"uuid": "copy"}, long_edge=0,
                    handoff="tiff16", color_space="sRGB")
        job = dict(command="export_preview", status="done",
                   params=dict(photo_uuid="copy", expected_catalog_identity=CATALOG_IDENTITY,
                               expected_access_mode="full", long_edge=0, handoff="tiff16"),
                   result=dict(ok=True, data=meta))
        args = dict(photo_uuid="copy", resume_job_id=job_id)
        with patch.object(self.fake, "get_job", create=True, return_value=job), patch.object(
                self.fake, "run", side_effect=AssertionError("unexpected render")):
            record = self.call("trlr_export_image", handoff="tiff16", **args)
            self.assertEqual(record["editor_status"], "file_only")
            self.assertEqual(record["bit_depth"], 16)
            self.assertEqual(Path(record["export_path"]).read_bytes(), pixels)
            self.call_error("trlr_export_image", handoff="jpeg100", **args)
            self.call_error("trlr_export_image", **args)
            meta["photo"]["uuid"] = "other"
            self.call_error("trlr_export_image", handoff="tiff16", **args)
            meta["photo"]["uuid"] = "copy"
            self.fake.outputs[job_id] = ("photo.jpg", jpeg_bytes((10, 20, 30)))
            self.call_error("trlr_export_image", handoff="tiff16", **args)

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


class EditorDiscoveryTests(unittest.TestCase):
    def test_inventory_is_read_only(self):
        from workbench_mcp.media_tools import detected_editors
        with tempfile.TemporaryDirectory() as temp, patch.object(sys, "platform", "darwin"), \
                patch("workbench_mcp.media_tools.Path", side_effect=lambda p: Path(temp)/"system") as paths, \
                patch("subprocess.run") as run, patch("subprocess.Popen") as start:
            paths.home.return_value = Path(temp)
            self.assertEqual(detected_editors(), [])
            for app in ("system/Adobe Photoshop 2027/Adobe Photoshop 2027.app",
                        "Applications/PhotoCraft.app"):
                info = Path(temp)/app/"Contents/Info.plist"
                info.parent.mkdir(parents=True)
                info.touch()
            self.assertEqual(detected_editors(), ["PhotoCraft", "Photoshop"])
            run.assert_not_called()
            start.assert_not_called()


class PhotoshopLaunchTests(unittest.TestCase):
    def test_windows_machine_registration_and_path_with_spaces(self):
        from unittest.mock import MagicMock
        from workbench_mcp import media_tools as media
        registry = MagicMock()
        exe = r'C:\Program Files\Adobe\Photoshop 2027\Photoshop.exe'
        registry.QueryValueEx.side_effect = [OSError(), ('"' + exe + '"', registry.REG_SZ)]
        pic = Path("file with spaces.tif")
        with patch.dict(sys.modules, winreg=registry), patch.object(sys, "platform", "win32"), \
                patch.object(Path, "is_file", return_value=True), patch.object(media.subprocess, "Popen") as start:
            self.assertEqual(media._open_photoshop(pic), "open_requested")
            self.assertEqual(start.call_args.args[0], [exe, str(pic.resolve())])
            self.assertEqual(registry.OpenKey.call_count, 2)

    def test_windows_unregistered_or_ambiguous_path_keeps_file(self):
        from unittest.mock import MagicMock
        from workbench_mcp import media_tools as media
        registry = MagicMock()
        with patch.dict(sys.modules, winreg=registry), patch.object(sys, "platform", "win32"), \
                patch.object(media.subprocess, "Popen") as start:
            for name in (r'Photoshop.exe', r'C:\Adobe\Photoshop.exe -arg', r'\\filehost\Apps\Photoshop.exe'):
                registry.QueryValueEx.return_value = (name, registry.REG_SZ)
                self.assertEqual(media._open_photoshop(Path("picture.tif")), "manual_open_required")
            start.assert_not_called()

    def test_editor_launch_failure_is_distinct_from_timeout(self):
        from workbench_mcp import media_tools as media
        pic = Path("picture.tif")
        with patch.object(sys, "platform", "win32"), patch.object(media, "_windows_photoshop", return_value="Photoshop.exe"), \
                patch.object(media.subprocess, "Popen", side_effect=OSError()):
            self.assertEqual(media._open_photoshop(pic), "open_failed")
        with patch.object(sys, "platform", "darwin"), patch.object(
                media.subprocess, "run", side_effect=media.subprocess.TimeoutExpired("open", 15)):
            self.assertEqual(media._open_photoshop(pic), "open_unknown")



class RawLinkTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import Mock
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.raw = self.root / 'same.ARW'
        self.raw.write_bytes(b'untouched')
        self.raw.with_suffix('.xmp').write_bytes(b'original')
        self.wb = Mock()
        self.wb.store.root = self.root
        self.client = self.wb.catalog_client.return_value
        self.client.client.base = 'http://127.0.0.1:17777'
        self.client.catalog_identity = CATALOG_IDENTITY
        self.snap = {'photo':{'uuid':'copy','master_uuid':'master'},'raw_path':str(self.raw),
                     'settings':{'Exposure2012':.55,'Temperature':5200,'Tint':7,'ToneCurvePV2012':[0,0,255,255],
                                 'MaskGroupBasedCorrections':[{'CorrectionName':'local'}]}}
        self.client.run.return_value = self.snap
        self.server = McpServer(self.wb)

    def prepare(self, **options):
        result = self.server.call_tool('trlr_export_image',dict(handoff='raw_xmp',photo_uuid='copy',**options))
        self.assertEqual(len(result['content']),1)
        return json.loads(result['content'][0]['text'])

    def test_virtual_copy_preserves_raw_and_existing_xmp(self):
        a = self.prepare()
        self.assertEqual(a,self.prepare())
        self.client.run.assert_called_with('get_develop_snapshot',{'photo_uuid':'copy','raw_handoff':True})
        self.assertNotIn('filter_params', a)
        self.assertEqual(Path(a['xmp_path']).name, 'same.xmp')
        self.assertIn('crs:Exposure2012="0.55"', Path(a['xmp_path']).read_text())
        self.assertEqual(a['master_uuid'],'master')
        self.assertIn('MaskGroupBasedCorrections',a['omitted']['skipped_structured_keys'])
        self.assertFalse(a['rendered'])
        self.assertEqual(Path(a['raw_path']).read_bytes(),b'untouched')
        self.assertEqual(self.raw.with_suffix('.xmp').read_bytes(),b'original')
        self.snap['settings']['Exposure2012']=.75
        b=self.prepare()
        self.assertNotEqual(a['handoff_id'],b['handoff_id'])
        self.assertEqual(hashlib.sha256(Path(a['xmp_path']).read_bytes()).hexdigest(),a['xmp_sha256'])
        Path(b['xmp_path']).write_bytes(b'user revision')
        with self.assertRaises(ValueError): self.prepare()
        self.assertEqual(Path(b['xmp_path']).read_bytes(),b'user revision')

    def test_no_fallback_to_render_or_wrong_file(self):
        for kwargs in [dict(include_preview=True),dict(max_edge=128),dict(open_in_photoshop=True)]:
            with self.assertRaises(ValueError): self.prepare(**kwargs)
        self.client.client.base='http://192.0.2.5:17777'
        with self.assertRaises(ValueError): self.prepare()
        self.client.run.assert_not_called()
        self.client.client.base='http://localhost:17777'
        self.snap.pop('raw_path')
        with self.assertRaisesRegex(ValueError,'plugin'): self.prepare()
        self.snap['raw_path']=str(self.raw)
        self.snap['photo']['uuid']='wrong'
        with self.assertRaises(ValueError): self.prepare()

    def test_distinct_virtual_copies_share_only_the_original(self):
        first = self.prepare()
        self.snap["photo"]["uuid"] = "second"
        result = self.server.call_tool("trlr_export_image", dict(photo_uuid="second", handoff="raw_xmp"))
        second = json.loads(result["content"][0]["text"])
        self.assertEqual(first["raw_path"], second["raw_path"])
        self.assertNotEqual(first["xmp_path"], second["xmp_path"])
        self.assertEqual(first["xmp_sha256"], second["xmp_sha256"])


if __name__ == "__main__":
    unittest.main()
