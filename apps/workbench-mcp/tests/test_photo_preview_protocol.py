"""Offline protocol tests for the fast photo preview tool and MCP startup.

`trlr_get_photo_preview` must go through ``Workbench.preview_photo`` with the
same validation, artifact publication, and pinned target semantics.
The server must use the canonical Runtime factory and registry path. Registry
objects remain process-local snapshots.
"""

import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

import workbench_mcp.server as server_module
from workbench.runtime import Workbench
from workbench.state import RuntimeState
from workbench.targets import LrOpsRouter
from workbench_mcp.server import McpServer, TOOLS, build_workbench

CATALOG_IDENTITY = "catalog-md5-v1:0123456789abcdef0123456789abcdef"


class ThumbnailBridge:
    """Minimal bridge fake for the fast catalog-thumbnail seam."""

    def __init__(self, base="http://127.0.0.1:17777", orientation="AB"):
        self.base = base
        self.token = None
        self.catalog_id = None
        self.orientation = orientation
        self.calls = []
        self.outputs = {}
        self.dimensions = (32, 24)

    def reachable(self):
        return True

    def run(self, command, params=None, timeout=None):
        params = dict(params or {})
        self.calls.append((command, params))
        if command == "probe_client":
            return {"access_mode": "full", "catalog_identity": CATALOG_IDENTITY,
                    "catalog_id": "test.lrcat", "sandbox": False,
                    "catalog_authorized": True,
                    "capabilities": {"expected_catalog_identity": True,
                                     "expected_access_mode": True,
                                     "develop_snapshot": True}}
        if command == "request_jpeg_thumbnail":
            assert params.get("expected_catalog_identity") == CATALOG_IDENTITY
            assert params.get("expected_access_mode") == "full"
            ref = f"thumb-{len(self.outputs)}"
            buffer = io.BytesIO()
            Image.new("RGB", self.dimensions, (120, 80, 40)).save(buffer, format="JPEG")
            self.outputs[ref] = buffer.getvalue()
            return {"output_ref": ref, "method": "requestJpegThumbnail",
                    "purpose": "fast", "freshness": "unverified",
                    "orientation": self.orientation}
        raise AssertionError(f"unexpected Lightroom command {command}")

    def fetch_output(self, output_ref, destination):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.outputs[output_ref])
        return destination


def call_tool(server, name, arguments, msg_id=1):
    return server.handle({"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}})


def tool_payload(response):
    result = response["result"]
    if result["isError"]:
        raise AssertionError(result["content"][0]["text"])
    return result


def payload_metadata(response):
    return json.loads(tool_payload(response)["content"][0]["text"])


def error_text(response):
    return response["result"]["content"][0]["text"]


class PreviewProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bridge = ThumbnailBridge()
        self.workbench = Workbench(RuntimeState(Path(self.tmp.name)), self.bridge)
        self.server = McpServer(self.workbench)

    def test_partial_batch_isolates_single_callback_timeout_and_bounds_repeated_failures(self):
        from workbench.lrops import ThumbnailCallbackTimeout
        original = self.workbench._preview_photo_on_client
        seen = []
        def preview(client, studio, probe, item, **kwargs):
            seen.append(item)
            if item in ('p', 'r'):
                raise ThumbnailCallbackTimeout("SDK callback expired")
            return original(client, studio, probe, item, **kwargs)
        with mock.patch.object(self.workbench, '_preview_photo_on_client', preview):
            with self.assertRaises(ThumbnailCallbackTimeout):
                self.workbench.preview_photos(['p','q'])
            self.assertEqual(seen, ['p'])
            seen.clear()
            rows = self.workbench.preview_photos(['p','q','r','s'], partial=True)
        self.assertEqual(seen, ['p','q','r'])
        self.assertEqual([x['state'] for x in rows], ['stopped','ready','stopped','not_started'])
        self.assertEqual(rows[0]['reason'], 'lightroom_callback_timeout')

    def test_hash_suppression_and_pending_batch(self):
        from workbench.lrops import JobPending
        args = dict(photo_uuid="p", display=False, known_previews={})
        first = payload_metadata(call_tool(self.server,"trlr_get_photo_preview",args))
        args["known_previews"]["p"] = first["preview_sha256"]
        again = tool_payload(call_tool(self.server,"trlr_get_photo_preview",args))
        self.assertEqual(len(again["content"]),1)
        orig = self.workbench._preview_photo_on_client
        def pending(client, studio, probe, item, **kwargs):
            if item == "q":
                raise JobPending("request_jpeg_thumbnail","job-1","running")
            return orig(client,studio,probe,item,**kwargs)
        with mock.patch.object(self.workbench,"_preview_photo_on_client",side_effect=pending):
            result = self.server.call_tool("trlr_get_photo_preview",
                dict(photo_uuids=["p","q","r"],partial=True,display=False))
        self.assertEqual(json.loads(result["content"][-2]["text"])["job_id"],"job-1")
        self.assertEqual(json.loads(result["content"][-1]["text"])["state"],"not_started")

    @staticmethod
    def displays(payload):
        return [json.loads(block["text"])["display"] for block in payload["content"]
                if block["type"] == "text" and "display" in json.loads(block["text"])]

    def test_local_reference_exists_for_oversized_lightroom_thumbnail(self):
        # A real Lightroom call requested 1024 and returned 1512x1008.
        # The body needs a real reference even when the native block is resized.
        self.bridge.dimensions = (1512, 1008)
        with mock.patch.dict("os.environ", {"LR_XMP_MIMIC_CLIENT_LOCAL_IMAGES": "1"}):
            payload = tool_payload(call_tool(self.server, "trlr_get_photo_preview",
                                            {"photo_uuid": "photo-1", "max_edge": 1024,
                                             "display": True}))
        displays = self.displays(payload)
        self.assertEqual(len(displays), 1, "missing usable reply-body image reference")
        reference = displays[0]
        self.assertEqual(reference["kind"], "local_file")
        self.assertEqual(reference["reply_image_markdown"],
                         f"![Lightroom 预览](<{Path(reference['path']).as_posix()}>)")
        path = Path(reference["path"])
        self.assertTrue(path.is_absolute() and path.is_file())
        native = next(block for block in payload["content"] if block["type"] == "image")
        self.assertEqual(path.read_bytes(), base64.b64decode(native["data"]))
        with Image.open(path) as image:
            self.assertLessEqual(max(image.size), 1024)
            delivered_size = list(image.size)
        metadata = json.loads(payload['content'][0]['text'])
        self.assertEqual(metadata['actual_size'], [1512, 1008])
        self.assertEqual(metadata['artifact']['dimensions'], [1512, 1008])
        self.assertEqual(metadata['delivered_image'], {
            'mime_type': 'image/jpeg', 'dimensions': delivered_size})
        self.assertEqual(delivered_size, [1024, 683])

    def test_delivered_dimensions_exist_without_source_metadata_or_local_display(self):
        source = io.BytesIO()
        Image.new('RGB', (600, 400), (120, 80, 40)).save(source, format='JPEG')
        payload = server_module._image_content_bytes(source.getvalue(), 256)
        metadata = json.loads(payload['content'][0]['text'])
        native = next(block for block in payload['content'] if block['type'] == 'image')
        with Image.open(io.BytesIO(base64.b64decode(native['data']))) as image:
            self.assertEqual(metadata['delivered_image']['dimensions'], list(image.size))
            self.assertEqual(image.size, (256, 171))
        self.assertEqual(self.displays(payload), [])

    def test_local_delivery_keeps_native_image_and_reuses_reference(self):
        with mock.patch.dict("os.environ", {"LR_XMP_MIMIC_CLIENT_LOCAL_IMAGES": "0"}):
            normal = tool_payload(call_tool(self.server, "trlr_get_photo_preview", {"photo_uuid": "photo-1"}))
        self.assertEqual(self.displays(normal), [])
        with mock.patch.dict("os.environ", {"LR_XMP_MIMIC_CLIENT_LOCAL_IMAGES": "1"}):
            first = tool_payload(call_tool(self.server, "trlr_get_photo_preview", {"photo_uuid": "photo-1", "display": True}))
            path = Path(self.displays(first)[0]["path"])
            modified = path.stat().st_mtime_ns
            again = tool_payload(call_tool(self.server, "trlr_get_photo_preview", {"photo_uuid": "photo-1", "display": True}))
        self.assertEqual(self.displays(first), self.displays(again))
        self.assertEqual(path.stat().st_mtime_ns, modified)
        native = lambda payload: [block for block in payload["content"] if block["type"] == "image"]
        self.assertEqual(native(normal), native(first))
        self.assertEqual(native(first), native(again))
        self.assertEqual(path.read_bytes(), base64.b64decode(native(first)[0]["data"]))
        self.assertEqual(sum(name == "request_jpeg_thumbnail" for name, _ in self.bridge.calls), 1)
        self.assertTrue(all("display" not in params for _, params in self.bridge.calls),
                        "display is a delivery option and must not reach Lightroom")

    def test_local_delivery_requires_explicit_display_and_zero_disables_it(self):
        native = lambda payload: [block for block in payload["content"] if block["type"] == "image"]
        with mock.patch.dict("os.environ", {"LR_XMP_MIMIC_CLIENT_LOCAL_IMAGES": "0"}):
            disabled = tool_payload(call_tool(self.server, "trlr_get_photo_preview", {"photo_uuid": "photo-1", "display": True}))
        self.assertEqual(self.displays(disabled), [])
        self.assertFalse((self.workbench.store.root / "image-delivery").exists())
        for value in (None, "1"):
            with self.subTest(value=value), mock.patch.dict("os.environ", {}):
                if value is None:
                    server_module.os.environ.pop("LR_XMP_MIMIC_CLIENT_LOCAL_IMAGES", None)
                else:
                    server_module.os.environ["LR_XMP_MIMIC_CLIENT_LOCAL_IMAGES"] = value
                payload = tool_payload(call_tool(self.server, "trlr_get_photo_preview", {"photo_uuid": "photo-1", "display": True}))
            self.assertEqual(native(payload), native(disabled))
            references = self.displays(payload)
            self.assertEqual(len(references), 1)
            self.assertEqual(references[0]["kind"], "local_file")
            self.assertEqual(references[0]["image_index"], 0)
            self.assertEqual(Path(references[0]["path"]).read_bytes(),
                             base64.b64decode(native(payload)[0]["data"]))
        self.assertEqual(sum(name == "request_jpeg_thumbnail" for name, _ in self.bridge.calls), 1)

    def test_default_keeps_local_references_and_internal_observation_can_opt_out(self):
        with mock.patch.dict("os.environ", {"LR_XMP_MIMIC_CLIENT_LOCAL_IMAGES": "1"}):
            internal = tool_payload(call_tool(self.server, "trlr_get_photo_preview",
                                             {"photo_uuid": "photo-1", "display": False}))
            self.assertTrue(any(block["type"] == "image" for block in internal["content"]))
            self.assertEqual(self.displays(internal), [])
            self.assertFalse((self.workbench.store.root / "image-delivery").exists())
            default = tool_payload(call_tool(self.server, "trlr_get_photo_preview",
                                            {"photo_uuid": "photo-1"}))
            self.assertEqual(len(self.displays(default)), 1)

    def test_invalid_display_is_rejected_before_lightroom_call(self):
        for value in (None, 0, 1, "true"):
            with self.subTest(value=value):
                response = call_tool(self.server, "trlr_get_photo_preview",
                                     {"photo_uuid": "photo-1", "display": value})
                self.assertTrue(response["result"]["isError"])
                self.assertIn("display must be boolean", error_text(response))
        self.assertEqual(self.bridge.calls, [])

    def test_schema_pins_the_arguments_the_handler_validates(self):
        tools = {tool["name"]: tool for tool in self.server.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
        schema = tools["trlr_get_photo_preview"]["inputSchema"]
        self.assertEqual(schema["oneOf"], [{"required": ["photo_uuid"]}, {"required": ["photo_uuids"]}])
        self.assertEqual(schema["properties"]["photo_uuids"]["maxItems"], 20)
        self.assertIs(schema["additionalProperties"], False)
        self.assertEqual(schema["properties"]["display"]["type"], "boolean")
        self.assertIs(schema["properties"]["display"]["default"], True)
        self.assertNotIn("default", schema["properties"]["size"])
        self.assertNotIn("default", schema["properties"]["preview_max_edge"])
        self.assertEqual((schema["properties"]["size"]["minimum"],
                          schema["properties"]["size"]["maximum"]), (64, 2048))
        self.assertIs(schema["properties"]["force"]["default"], False)
        self.assertEqual(schema["properties"]["force"]["type"], "boolean")

    def test_invalid_arguments_are_errors_and_never_reach_lightroom(self):
        bad_calls = [
            {"photo_uuid": "photo-1", "size": True},
            {"photo_uuid": "photo-1", "size": 1024.5},
            {"photo_uuid": "photo-1", "size": 63},
            {"photo_uuid": "photo-1", "size": 2049},
            {"photo_uuid": "photo-1", "force": "false"},
            {"photo_uuid": "photo-1", "force": 1},
            {"photo_uuid": "photo-1", "display": "true"},
            {"photo_uuid": "photo-1", "max_edge": True},
            {"photo_uuid": "photo-1", "max_edge": 63},
            {"photo_uuid": "photo-1", "max_edge": 4096},
            {"photo_uuid": ""},
            {"photo_uuid": "photo-1", "unexpected": True},
            {"photo_uuid": "photo-1", "compact": "false"},
            {"photo_uuid": "photo-1", "compact": 1},
            {"photo_uuid": "photo-1", "preview_max_edge": None},
            {"photo_uuid": "photo-1", "preview_max_edge": True},
            {"photo_uuid": "photo-1", "preview_max_edge": 2049},
        ]
        for arguments in bad_calls:
            with self.subTest(arguments=arguments):
                response = call_tool(self.server, "trlr_get_photo_preview", arguments)
                self.assertTrue(response["result"]["isError"], arguments)
                self.assertTrue(error_text(response).startswith("error:"), arguments)
        self.assertEqual(self.bridge.calls, [])

    def test_compact_preview_preserves_bounded_jpeg_and_cache_evidence(self):
        self.bridge.dimensions = (1008, 1512)
        args = {"photo_uuid": "photo-1", "max_edge": 256, "display": False}
        def fetch(**options):
            payload = tool_payload(call_tool(self.server, "trlr_get_photo_preview", {**args, **options}))
            meta, image = payload["content"][:2]
            return json.loads(meta["text"]), base64.b64decode(image["data"])

        brief, jpeg = fetch(compact=True)
        self.assertEqual(brief["photo_uuid"], "photo-1")
        self.assertEqual(brief["freshness"], "unverified")
        self.assertFalse(brief["cached"])
        self.assertNotIn("artifact", brief)
        self.assertNotIn("preview_path", brief)
        with Image.open(io.BytesIO(jpeg)) as image:
            self.assertEqual(image.size, (171, 256))
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(brief["delivered_image"], {
                "dimensions": list(image.size), "mime_type": "image/jpeg", "bytes": len(jpeg)})
        cached, same = fetch(compact=True)
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["freshness"], "cached_unverified")
        self.assertEqual(jpeg, same)
        full, original = fetch()
        self.assertEqual(original, jpeg)
        self.assertEqual(full["actual_size"], [1008, 1512])
        self.assertIn("artifact", full)
        self.assertLess(len(json.dumps(cached)), len(json.dumps(full)))
        self.assertEqual(fetch(compact=False)[0], full)

    def test_explicit_preview_override_is_one_call_only(self):
        self.bridge.dimensions = (2400, 1200)
        self.workbench.presentation.update(codex_preview_max_edge=768)
        for opts, expected in [({}, 768), ({"max_edge": 1536}, 768),
                               ({"preview_max_edge": 1536}, 1536),
                               ({"preview_max_edge": 256}, 256), ({}, 768)]:
            result = tool_payload(call_tool(self.server, "trlr_get_photo_preview",
                                  {"photo_uuid": "p", "display": False, **opts}))
            self.assertEqual(json.loads(result["content"][0]["text"])["requested_size"], expected)
            jpeg = base64.b64decode(result["content"][1]["data"])
            with Image.open(io.BytesIO(jpeg)) as photo:
                self.assertEqual(photo.width, expected)
        self.assertEqual(self.workbench.presentation.get()["codex_preview_max_edge"], 768)

    def test_render_then_cache_returns_the_same_artifact(self):
        rendered = tool_payload(call_tool(self.server, "trlr_get_photo_preview",
                                          {"photo_uuid": "photo-1", "size": 640,
                                           "max_edge": 64, "display": True}))
        self.assertEqual(len(rendered["content"]), 4)
        self.assertEqual(self.displays(rendered)[0]["kind"], "local_file")
        self.assertEqual(rendered["content"][2]["type"], "image")
        self.assertEqual(rendered["structuredContent"], json.loads(rendered["content"][3]["text"]))
        first = json.loads(rendered["content"][0]["text"])
        self.assertFalse(first["cached"])
        self.assertEqual(first["freshness"], "unverified")
        self.assertEqual(first["artifact"]["evidence_status"], "unverified")
        self.assertNotIn("preview_path", first)

        cached_result = tool_payload(call_tool(self.server, "trlr_get_photo_preview",
                                               {"photo_uuid": "photo-1", "size": 640,
                                                "max_edge": 64, "display": True}))
        self.assertEqual(len(cached_result["content"]), 3)
        self.assertNotIn("structuredContent", cached_result)
        cached = json.loads(cached_result["content"][0]["text"])
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["freshness"], "cached_unverified")
        for field in ("key", "actual_size", "bytes", "orientation", "method",
                      "color_space"):
            self.assertEqual(cached[field], first[field], field)
        self.assertNotIn("preview_url", first)
        self.assertNotIn("preview_url", first["artifact"])
        self.assertEqual(cached["artifact"]["sha256"], first["artifact"]["sha256"])
        self.assertEqual(cached["artifact"]["source"], first["artifact"]["source"])
        self.assertNotIn("preview_path", cached)
        # The cache hit re-probes Catalog identity, then answers from published
        # metadata without requesting thumbnail bytes again.
        self.assertEqual([name for name, _ in self.bridge.calls],
                         ["probe_client", "request_jpeg_thumbnail", "probe_client"])

class McpStartupTests(unittest.TestCase):
    def test_build_workbench_uses_the_canonical_registry_path(self):
        workbench = build_workbench()
        self.assertIsInstance(workbench.lrops, LrOpsRouter)
        self.assertEqual(workbench.lrops.registry.path,
                         workbench.store.root / "config.json")
        self.assertEqual(workbench.lrops.target_id, "local")

    def test_main_serves_a_router_backed_workbench(self):
        with mock.patch.object(server_module, "McpServer") as mcp:
            server_module.main()
        workbench = mcp.call_args[0][0]
        self.assertIsInstance(workbench.lrops, LrOpsRouter)
        self.assertEqual(workbench.lrops.registry.path,
                         workbench.store.root / "config.json")

    def test_the_preview_tool_is_still_registered(self):
        names = {tool["name"] for tool in TOOLS}
        self.assertIn("trlr_get_photo_preview", names)


if __name__ == "__main__":
    unittest.main()
