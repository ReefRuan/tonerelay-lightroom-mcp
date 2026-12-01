"""Unit and mock-bridge integration tests for scene_batch workflow."""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import io
import json
import os
import shutil
import sys
from unittest import mock
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

import numpy as np
from PIL import Image

PLUGIN_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_ROOT = PLUGIN_DIR / "scripts"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from scene_batch.batch_sync import (
    apply_anchor_settings,
    build_sync_plan,
    execute_sync,
    extract_recipe_diff,
    read_anchors_from_lightroom,
)
from scene_batch.contact_audit import run_audit
from scene_batch.crop_math import compute_lr_crop, exif_to_lr_orientation, lr_raw_to_display_box
from scene_batch.lrops_client import (
    JobInterrupted,
    LrOpsBridgeClient,
    LrOpsError,
    discover_tonerelay_config,
    load_tonerelay_config,
    validate_wb_patch,
)
from scene_batch.scene_segment import (
    cluster_segments,
    compute_lab_metrics,
    pick_anchors_and_outliers,
    resegment_from_json,
    rgb_to_lab,
    run_segmentation,
    segment_timeline,
)


def _make_synthetic_jpeg(path: Path, base_rgb: tuple[int, int, int], patch_rgb: tuple[int, int, int] | None = None) -> None:
    arr = np.full((120, 160, 3), base_rgb, dtype=np.uint8)
    # Add neutral grey wall area (30%) and foreground patch if requested
    if patch_rgb is not None:
        arr[40:110, 40:120] = patch_rgb
    # Add subtle texture for non-zero sharpness
    arr[::4, ::4] = np.clip(arr[::4, ::4].astype(np.int16) + 8, 0, 255).astype(np.uint8)
    Image.fromarray(arr).save(path, format="JPEG", quality=92)


class _MockBridgeState:
    def __init__(self, tmp_dir: Path):
        self.tmp_dir = tmp_dir
        self.catalog_identity = "catalog-md5-v1:testcat"
        self.access_mode = "full"
        self.photos: dict[str, dict] = {}
        self.settings: dict[str, dict] = {}
        self.jobs: dict[str, dict] = {}
        self.outputs: dict[str, bytes] = {}
        self.mutations: list[str] = []
        self.fail_batch_at: int | None = None
        self.conflict_on_apply_for: set[str] = set()
        self.readback_overrides: dict[str, dict] = {}
        self.readback_override_after_apply: dict[str, dict] = {}
        self.batch_posts: list[dict] = []
        self.batch_executions: list[str] = []
        self.apply_request_ids: list[str] = []
        self.batch_requests: dict[str, tuple[dict, str]] = {}
        self.batch_lookup_count = 0
        self.drop_batch_response_once = False
        self.interrupt_batch_once = False
        self.fail_job_poll_once = False
        self.fail_export_for: set[str] = set()
        self.export_posts: list[dict] = []

    def add_master(self, uuid_str: str, file_name: str, flag: str = "pick", settings: dict | None = None, *, width: int = 7008, height: int = 4672, lr_orientation: str = "AB"):
        self.photos[uuid_str] = {
            "uuid": uuid_str,
            "file_name": file_name,
            "copy_name": "",
            "is_virtual_copy": False,
            "master_uuid": uuid_str,
            "edit_protected": False,
            "flag": flag,
            "rating": 0,
            "width": width,
            "height": height,
        }
        self.settings[uuid_str] = dict(settings or {
            "WhiteBalance": "As Shot",
            "Exposure2012": 0.0,
            "Contrast2012": 0,
            "Highlights2012": 0,
            "Shadows2012": 0,
            "orientation": lr_orientation,
        })

    def add_vc(
        self,
        uuid_str: str,
        master_uuid: str,
        copy_name: str = "TRLR Scene",
        settings: dict | None = None,
        *,
        edit_protected: bool = False,
    ):
        master = self.photos[master_uuid]
        self.photos[uuid_str] = {
            "uuid": uuid_str,
            "file_name": master["file_name"],
            "copy_name": copy_name,
            "is_virtual_copy": True,
            "master_uuid": master_uuid,
            "edit_protected": edit_protected,
            "flag": master["flag"],
            "rating": master["rating"],
            "width": master["width"],
            "height": master["height"],
        }
        self.settings[uuid_str] = dict(settings or self.settings[master_uuid])


def _make_handler(state: _MockBridgeState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/health":
                self._send_json(200, {"ok": True, "version": "0.8.0.0"})
                return
            if self.path.startswith("/jobs/lookup?"):
                request_id = self.path.split("request_id=", 1)[-1]
                state.batch_lookup_count += 1
                jobs = [
                    dict(state.jobs[job_id])
                    for payload, job_id in state.batch_requests.values()
                    if payload.get("params", {}).get("request_id") == request_id
                ]
                self._send_json(200, {"jobs": jobs})
                return
            if self.path.startswith("/jobs/"):
                jid = self.path.split("/jobs/", 1)[1]
                job = state.jobs.get(jid)
                if job and state.fail_job_poll_once and job.get("command") == "export_preview":
                    state.fail_job_poll_once = False
                    self._send_json(500, {"error": "temporary poll failure"})
                    return
                if not job:
                    self._send_json(404, {"error": "not found"})
                else:
                    self._send_json(200, job)
                return
            if self.path.startswith("/files/") and self.path.endswith("/output"):
                ref = self.path.split("/")[2]
                data = state.outputs.get(ref)
                if data is None:
                    self._send_json(404, {"error": "no output"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self._send_json(404, {"error": "unknown route"})

        def do_POST(self):
            if self.path != "/jobs":
                self._send_json(404, {"error": "unknown route"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            cmd = body["command"]
            params = body.get("params") or {}
            if cmd == "export_preview":
                state.export_posts.append(body)
            if cmd == "command_batch":
                state.batch_posts.append(body)
                request_id = params.get("request_id")
                previous = state.batch_requests.get(request_id)
                if previous is not None:
                    previous_payload, previous_job_id = previous
                    if previous_payload != body:
                        self._send_json(409, {"error": "request_id is already bound to a different batch payload"})
                        return
                    self._send_json(200, {"job_id": previous_job_id})
                    return
            jid = str(uuid.uuid4())
            if cmd == "command_batch" and state.interrupt_batch_once:
                state.interrupt_batch_once = False
                job = {
                    "job_id": jid,
                    "command": cmd,
                    "params": params,
                    "group": body.get("group") or "scene-batch",
                    "status": "interrupted",
                    "error": "simulated Bridge interruption",
                }
                state.jobs[jid] = job
                state.batch_requests[params.get("request_id")] = (body, jid)
                self._send_json(200, {"job_id": jid})
                return
            result = self._exec_cmd(cmd, params, jid)
            job = {
                "job_id": jid,
                "command": cmd,
                "params": params,
                "group": body.get("group") or "scene-batch",
                "status": "done" if result.get("ok") else "failed",
                "result": result,
            }
            state.jobs[jid] = job
            if cmd == "command_batch":
                state.batch_requests[params.get("request_id")] = (body, jid)
                if state.drop_batch_response_once:
                    state.drop_batch_response_once = False
                    self.send_response(200)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self._send_json(200, {"job_id": jid})

        def _exec_single(self, cmd: str, params: dict, jid: str) -> dict:
            if cmd == "probe_client":
                return {
                    "ok": True,
                    "data": {
                        "catalog_open": True,
                        "catalog_authorized": True,
                        "access_mode": state.access_mode,
                        "catalog_identity": state.catalog_identity,
                    },
                }
            if cmd == "list_folder_photos":
                return {"ok": True, "data": {"photos": list(state.photos.values()), "complete": True}}
            if cmd == "get_develop_snapshot":
                uid = params["photo_uuid"]
                settings = dict(state.settings[uid])
                settings.update(state.readback_overrides.get(uid, {}))
                return {"ok": True, "data": {"photo": state.photos[uid], "settings": settings}}
            if cmd == "apply_candidate":
                uid = params["photo_uuid"]
                p = state.photos[uid]
                if not p["is_virtual_copy"]:
                    return {"ok": False, "error": "apply_candidate refuses master"}
                if (
                    params.get("expected_catalog_identity") != state.catalog_identity
                    or params.get("expected_access_mode") != state.access_mode
                    or params.get("require_in_place_guard") is not True
                    or params.get("field_guard_v1") is not True
                    or params.get("expected_settings_snapshot") != state.settings[uid]
                ):
                    return {"ok": False, "error": "apply_candidate guarded Catalog or field contract mismatch"}
                if uid in state.conflict_on_apply_for or p.get("edit_protected") is True:
                    return {"ok": True, "data": {"photo": p, "status": "conflict", "code": "copy_protected", "applied": False}}
                state.settings[uid].update(params["settings"])
                if uid in state.readback_override_after_apply:
                    state.readback_overrides[uid] = dict(state.readback_override_after_apply[uid])
                state.apply_request_ids.append(params["request_id"])
                if "Temperature" in params["settings"] or "Tint" in params["settings"]:
                    state.settings[uid]["WhiteBalance"] = "Custom"
                state.mutations.append(f"apply:{uid}")
                return {"ok": True, "data": {"photo": p, "before": {}, "after": state.settings[uid]}}
            if cmd == "export_preview":
                uid = params["photo_uuid"]
                if uid in state.fail_export_for:
                    return {"ok": False, "error": "export_preview: render_failed (simulated)"}
                buf = io.BytesIO()
                # Deterministic high-frequency image (~180-220 KB at q=95) so max_file_kb tests real compression
                rng = np.random.default_rng(42)
                noisy = rng.integers(30, 225, size=(480, 720, 3), dtype=np.uint8)
                Image.fromarray(noisy).save(buf, format="JPEG", quality=95)
                state.outputs[jid] = buf.getvalue()
                state.mutations.append(f"export:{uid}")
                return {"ok": True, "data": {"photo": state.photos[uid], "output_ref": jid, "color_space": "sRGB"}}
            return {"ok": False, "error": f"Unknown cmd {cmd}"}

        def _exec_cmd(self, cmd: str, params: dict, jid: str) -> dict:
            if cmd != "command_batch":
                return self._exec_single(cmd, params, jid)
            state.batch_executions.append(params["request_id"])
            entries = params.get("commands") or []
            results = []
            for idx, entry in enumerate(entries, start=1):
                if state.fail_batch_at == idx:
                    state.fail_batch_at = None
                    return {
                        "ok": False,
                        "error": f"Simulated failure at {idx}",
                        "failed_at_index": idx,
                        "results_so_far": results,
                    }
                res = self._exec_single(entry["command"], entry.get("params") or {}, f"{jid}-{idx}")
                if not res.get("ok"):
                    return {
                        "ok": False,
                        "error": res.get("error"),
                        "failed_at_index": idx,
                        "results_so_far": results,
                    }
                results.append({"command": entry["command"], "ok": True, "data": res["data"]})
            return {"ok": True, "data": {"results": results}}

    return Handler


def _write_mock_config(state: _MockBridgeState, config_path: Path) -> Path:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({
        "targets": {
            "active": "mock",
            "targets": [{
                "id": "mock",
                "base": "http://127.0.0.1:17777",
                "catalog_identity": state.catalog_identity,
                "access_mode": state.access_mode,
            }],
        },
    }), encoding="utf-8")
    return config_path


def _start_mock_bridge(state: _MockBridgeState, config_path: Path):
    config_path = _write_mock_config(state, config_path)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = LrOpsBridgeClient(
        base=f"http://127.0.0.1:{server.server_address[1]}",
        token=None,
        catalog_identity=state.catalog_identity,
        access_mode=state.access_mode,
        config_path=config_path,
    )
    return server, client


def _simple_sync_plan(
    state: _MockBridgeState,
    target_vcs: dict[str, str] | None,
    *,
    exposure: float = 0.25,
    contrast: int | None = None,
) -> dict:
    stems = [Path(photo["file_name"]).stem.upper() for photo in state.photos.values() if not photo["is_virtual_copy"]]
    scenes = {
        "photos": [
            {"stem": stem, "scene_id": "S01", "orientation": 1}
            for stem in stems
        ],
        "scenes": [{"scene_id": "S01", "stems": stems}],
    }
    recipe_settings = {"Exposure2012": exposure}
    if contrast is not None:
        recipe_settings["Contrast2012"] = contrast
    recipes = {"scenes": {"S01": {"settings": recipe_settings}}}
    return build_sync_plan(
        scenes,
        recipes,
        list(state.photos.values()),
        flag_filter="all",
        target_vcs=target_vcs,
    )


class SceneBatchWorkflowTests(unittest.TestCase):
    def test_rgb_to_lab_and_red_patch_immunity(self):
        white = rgb_to_lab(np.full((4, 4, 3), 255, dtype=np.uint8))
        self.assertAlmostEqual(float(white[0, 0, 0]), 100.0, delta=0.5)
        self.assertAlmostEqual(float(white[0, 0, 1]), 0.0, delta=0.5)
        self.assertAlmostEqual(float(white[0, 0, 2]), 0.0, delta=0.5)

        # 60% neutral wall + 40% bright red clothing patch should still read neutral near 0
        arr = np.full((100, 100, 3), (185, 185, 185), dtype=np.uint8)
        arr[0:40, :] = (230, 30, 30)
        m = compute_lab_metrics(arr)
        self.assertLess(abs(m["neutral_a"]), 2.0)
        self.assertLess(abs(m["neutral_b"]), 2.0)

    def test_timeline_segmentation_clustering_and_outlier(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inp = root / "photos"
            out = root / "seg"
            inp.mkdir()

            # 40-photo shoot: RoomA (10, cool), RoomB (8, warm), RoomA (10, cool), Kitchen (3, green), RoomB (9, warm)
            layout = (
                [("cool", (165, 180, 210))] * 10
                + [("warm", (210, 185, 145))] * 8
                + [("cool", (165, 180, 210))] * 10
                + [("green", (160, 200, 165))] * 3
                + [("warm", (210, 185, 145))] * 9
            )
            for idx, (kind, rgb) in enumerate(layout, start=1):
                col = (252, 250, 255) if idx == 4 else rgb  # intentional overexposed outlier in RoomA
                _make_synthetic_jpeg(inp / f"DSC{1000 + idx:04d}.jpg", col)

            res = run_segmentation(inp, out, min_segment=3, time_gap_sec=180.0, wb_jump_threshold=5.0, cluster_threshold=6.0)
            self.assertEqual(res["photo_count"], 40)
            # 5 timeline segments clustered into 3 lighting scenes (cool, warm, green)
            self.assertGreaterEqual(res["segment_count"], 4)
            self.assertEqual(res["scene_count"], 3)
            self.assertTrue(Path(res["color_barcode"]).is_file())
            self.assertTrue(Path(res["scene_overview"]).is_file())

            scenes_doc = json.loads(Path(res["scenes_json"]).read_text(encoding="utf-8"))
            flagged = {p["stem"]: p["outlier_reasons"] for p in scenes_doc["photos"] if p["is_outlier"]}
            self.assertIn("DSC1004", flagged)
            self.assertTrue(any(r in flagged["DSC1004"] for r in ("overexposed", "highlight_clip")))

            # Delete original JPEGs and prove resegment_from_json works with zero photo-folder disk reads
            for jpg in inp.glob("*.jpg"):
                jpg.unlink()
            reseg_out = root / "reseg"
            reseg = resegment_from_json(
                Path(res["scenes_json"]), reseg_out,
                min_segment=3, time_gap_sec=180.0, wb_jump_threshold=5.0, cluster_threshold=6.0,
            )
            self.assertEqual(reseg["photo_count"], 40)
            self.assertEqual(reseg["scene_count"], 3)
            self.assertTrue(Path(reseg["color_barcode"]).is_file())
            self.assertIsNone(reseg["scene_overview"])

    def test_strong_time_gaps_each_create_a_boundary(self):
        photos = [
            {
                "stem": f"P{index}",
                "timestamp": timestamp,
                "neutral_a": 0.0,
                "neutral_b": 0.0,
                "neutral_l": 50.0,
                "hist_l": np.zeros(8),
                "hist_a": np.zeros(12),
                "hist_b": np.zeros(12),
                "bv": None,
            }
            for index, timestamp in enumerate((0.0, 1_000.0, 10_000.0), start=1)
        ]

        segments = segment_timeline(
            photos,
            window=1,
            min_segment=5,
            time_gap_sec=180.0,
            wb_jump_threshold=6.0,
        )

        self.assertEqual([segment["stems"] for segment in segments], [["P1"], ["P2"], ["P3"]])

    def test_wb_guard_and_explicit_virtual_copy_protection(self):
        with self.assertRaises(ValueError):
            validate_wb_patch({"Temperature": 4500}, {"WhiteBalance": "As Shot"})
        validate_wb_patch({"Temperature": 4500, "Tint": 8}, {"WhiteBalance": "As Shot"})

        with tempfile.TemporaryDirectory() as td:
            state = _MockBridgeState(Path(td))
            state.add_master("m-1", "P1.jpg")
            state.add_master("m-2", "P2.jpg")
            state.add_master("m-3", "P3.jpg")
            # The display name is deliberately misleading in both directions. Protection comes only
            # from the explicit Lightroom field returned with the virtual-copy metadata.
            state.add_vc("vc-editable", "m-1", copy_name="Read-Only Copy", edit_protected=False)
            state.add_vc("vc-protected", "m-2", copy_name="TRLR Scene", edit_protected=True)
            state.add_vc("vc-unreported", "m-3", copy_name="TRLR Scene")
            state.photos["vc-unreported"].pop("edit_protected")
            scenes = {
                "photos": [
                    {"stem": "P1", "scene_id": "S01", "orientation": 1},
                    {"stem": "P2", "scene_id": "S01", "orientation": 1},
                    {"stem": "P3", "scene_id": "S01", "orientation": 1},
                ],
                "scenes": [{"scene_id": "S01"}],
            }
            recipes = {"scenes": {"S01": {"settings": {"Exposure2012": 0.25}}}}
            plan = build_sync_plan(
                scenes,
                recipes,
                list(state.photos.values()),
                target_vcs={"P1": "vc-editable", "P2": "vc-protected", "P3": "vc-unreported"},
            )
            self.assertEqual([item["vc_uuid"] for item in plan["items"]], ["vc-editable"])
            self.assertEqual([entry["vc_uuid"] for entry in plan["skipped"]], ["vc-protected", "vc-unreported"])
            self.assertTrue(all(
                entry["reason"] == "selected_virtual_copy_protected_or_missing_protection_state"
                for entry in plan["skipped"]
            ))

    def test_crop_math_orientations_and_rotated_corners(self):
        import math
        self.assertEqual(exif_to_lr_orientation(1), "AB")
        self.assertEqual(exif_to_lr_orientation(6), "BC")
        self.assertEqual(exif_to_lr_orientation(3), "CD")
        self.assertEqual(exif_to_lr_orientation(8), "DA")

        # Portrait DA (EXIF 8): trimming top 20% of displayed image must map to CropRight == 0.8
        crop_da = compute_lr_crop({"box": [0.0, 0.2, 1.0, 1.0], "aspect": "free"}, disp_width=2000, disp_height=3000, lr_orientation="DA")
        self.assertAlmostEqual(crop_da["CropRight"], 0.8, places=5)
        self.assertAlmostEqual(crop_da["CropLeft"], 0.0, places=5)
        self.assertAlmostEqual(crop_da["CropTop"], 0.0, places=5)
        self.assertAlmostEqual(crop_da["CropBottom"], 1.0, places=5)

        # Rotated corners must remain strictly inside frame for AB, DA, BC, CD across negative/positive angles & edge centers
        for ori, (w, h) in (("AB", (7008, 4672)), ("DA", (4672, 7008)), ("BC", (4672, 7008)), ("CD", (7008, 4672))):
            for angle in (-12.0, -3.5, 0.0, 4.0, 11.5):
                spec = {"angle": angle, "zoom": 1.35, "center_x": 0.88, "center_y": 0.14, "aspect": "original"}
                c = compute_lr_crop(spec, disp_width=w, disp_height=h, lr_orientation=ori)
                u0, v0, u1, v1 = lr_raw_to_display_box(c["CropLeft"], c["CropTop"], c["CropRight"], c["CropBottom"], ori)
                cx = 0.5 * (u0 + u1) * w
                cy = 0.5 * (v0 + v1) * h
                hw = 0.5 * (u1 - u0) * w
                hh = 0.5 * (v1 - v0) * h
                rad = math.radians(angle)
                ca, sa = math.cos(rad), math.sin(rad)
                for sx in (-1.0, 1.0):
                    for sy in (-1.0, 1.0):
                        px = cx + (sx * hw * ca - sy * hh * sa)
                        py = cy + (sx * hw * sa + sy * hh * ca)
                        self.assertGreaterEqual(px, -1e-3, msg=(ori, angle, px, py))
                        self.assertLessEqual(px, w + 1e-3, msg=(ori, angle, px, py))
                        self.assertGreaterEqual(py, -1e-3, msg=(ori, angle, px, py))
                        self.assertLessEqual(py, h + 1e-3, msg=(ori, angle, px, py))

    def test_mock_bridge_end_to_end_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_dir = root / "raw"
            seg_dir = root / "seg"
            exp_dir = root / "exports"
            aud_dir = root / "audit"
            raw_dir.mkdir()

            state = _MockBridgeState(root)
            for i in range(1, 7):
                stem = f"DSC200{i}"
                rgb = (165, 180, 210) if i <= 3 else (210, 185, 145)
                _make_synthetic_jpeg(raw_dir / f"{stem}.jpg", rgb)
                if i == 5:
                    state.add_master(f"m-{i}", f"{stem}.jpg", flag="pick", width=4672, height=7008, lr_orientation="DA")
                else:
                    state.add_master(f"m-{i}", f"{stem}.jpg", flag="pick")

            # Every planned edit is assigned an exact VC UUID. Names do not decide edit protection.
            state.add_vc("vc-anchor-1", "m-1", copy_name="TRLR Anchor 1", settings={
                "WhiteBalance": "Custom", "Temperature": 4600, "Tint": 6,
                "Exposure2012": 0.45, "Clarity2012": 8, "CropTop": 0.1,
            })
            state.add_vc("vc-anchor-2", "m-4", copy_name="TRLR Anchor 2", settings={
                "WhiteBalance": "Custom", "Temperature": 3800, "Tint": -4,
                "Exposure2012": 0.35, "Clarity2012": 8,
            })
            state.add_vc("vc-target-2", "m-2", copy_name="Read-Only Copy")
            state.add_vc("vc-target-3", "m-3", copy_name="TRLR Scene")
            state.add_vc("vc-target-5", "m-5", copy_name="交付版-勿改")
            state.add_vc("vc-prot-6", "m-6", copy_name="TRLR Scene", edit_protected=True)
            mock_config = _write_mock_config(state, root / "mock-config.json")

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                client = LrOpsBridgeClient(
                    base=f"http://127.0.0.1:{port}",
                    token=None,
                    catalog_identity=state.catalog_identity,
                    access_mode="full",
                    config_path=mock_config,
                )
                # Wrong catalog identity must fail
                bad_client = LrOpsBridgeClient(
                    base=f"http://127.0.0.1:{port}",
                    token=None,
                    catalog_identity="catalog-md5-v1:wrong",
                    access_mode="full",
                    config_path=mock_config,
                )
                with self.assertRaises(LrOpsError):
                    bad_client.probe()

                seg_res = run_segmentation(raw_dir, seg_dir, min_segment=2, wb_jump_threshold=4.0)
                scenes_doc = json.loads(Path(seg_res["scenes_json"]).read_text(encoding="utf-8"))
                self.assertEqual(scenes_doc["scene_count"], 2)

                recipes = read_anchors_from_lightroom(
                    client,
                    scenes_doc,
                    {"S01": "vc-anchor-1", "S02": "vc-anchor-2"},
                    include_crop=False,
                )
                # CropTop excluded by default, Temperature & Tint preserved together
                s01_recipe = recipes["scenes"]["S01"]["settings"]
                self.assertNotIn("CropTop", s01_recipe)
                self.assertEqual(s01_recipe["Temperature"], 4600)
                self.assertEqual(s01_recipe["Tint"], 6)

                catalog_photos = client.list_folder_photos(["f1"], include_virtual_copies=True)
                plan = build_sync_plan(
                    scenes_doc,
                    recipes,
                    catalog_photos,
                    flag_filter="pick",
                    overrides={
                        "DSC2002": {
                            "Exposure2012_delta": -0.25,
                            "crop": {"angle": -1.5, "zoom": 1.3, "center_x": 0.45, "center_y": 0.4, "aspect": "original"},
                        },
                        "DSC2005": {
                            "crop": {"angle": 2.0, "zoom": 1.25, "center_x": 0.5, "center_y": 0.35, "aspect": "original"},
                        },
                    },
                    target_vcs={
                        "DSC2001": "vc-anchor-1",
                        "DSC2002": "vc-target-2",
                        "DSC2003": "vc-target-3",
                        "DSC2004": "vc-anchor-2",
                        "DSC2005": "vc-target-5",
                        "DSC2006": "vc-prot-6",
                    },
                )
                # DSC2006 is skipped because its explicitly selected VC reports edit_protected=true.
                self.assertEqual(plan["item_count"], 5)
                self.assertEqual(plan["skipped_count"], 1)
                self.assertEqual(plan["skipped"][0]["stem"], "DSC2006")

                state_path = root / "sync_state.json"
                # Dry-run produces zero mutations
                dry = execute_sync(client, plan, state_path, output_dir=exp_dir, dry_run=True)
                self.assertTrue(dry["dry_run"])
                self.assertEqual(len(state.mutations), 0)

                # The bridge accepts the first durable batch but loses its POST response. The first
                # chunk stays pending while the disjoint second chunk can finish in this invocation.
                state.drop_batch_response_once = True
                unknown = execute_sync(client, plan, state_path, output_dir=exp_dir, batch_size=3)
                self.assertFalse(unknown["ok"])
                self.assertEqual(unknown["status"], "unknown")
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                first_request_id = saved["pending_batch"]["request_id"]
                self.assertEqual(saved["pending_batch"]["status"], "unknown")
                self.assertEqual(saved["pending_batch"]["payload"]["params"]["request_id"], first_request_id)
                self.assertEqual(saved["binding"], {
                    "catalog_identity": state.catalog_identity,
                    "access_mode": state.access_mode,
                })
                self.assertEqual(len(state.batch_posts), 2)
                self.assertEqual(len(state.batch_executions), 2)
                self.assertEqual(len(state.apply_request_ids), 5)
                self.assertEqual(unknown["exported_count"], 2)
                self.assertEqual(
                    {m for m in state.mutations if m.startswith("export:")},
                    {"export:vc-target-5", "export:vc-anchor-2"},
                )

                res = execute_sync(client, plan, state_path, output_dir=exp_dir, batch_size=3)
                self.assertEqual(res["exported_count"], 3)
                self.assertEqual(res["mismatches_count"], 0)
                self.assertTrue(res["ok"])
                self.assertEqual(state.batch_lookup_count, 1)
                self.assertEqual(len(state.batch_posts), 2)  # reconciliation did not create a third job
                self.assertEqual(len(state.batch_executions), 2)
                self.assertEqual(len(state.apply_request_ids), 5)
                self.assertEqual(len(set(state.apply_request_ids)), 5)
                self.assertFalse(any(m.startswith("create_vc:") for m in state.mutations))

                posted_outer_ids = [body["params"]["request_id"] for body in state.batch_posts]
                self.assertEqual(posted_outer_ids.count(first_request_id), 1)
                self.assertEqual(posted_outer_ids, state.batch_executions)
                seen_nested_ids = set()
                for body in state.batch_posts:
                    outer_id = body["params"]["request_id"]
                    uuid.UUID(outer_id)
                    for entry in body["params"]["commands"]:
                        params = entry["params"]
                        nested_id = params["request_id"]
                        uuid.UUID(nested_id)
                        self.assertNotEqual(nested_id, outer_id)
                        self.assertNotIn(nested_id, seen_nested_ids)
                        seen_nested_ids.add(nested_id)
                        self.assertEqual(params["expected_catalog_identity"], state.catalog_identity)
                        self.assertEqual(params["expected_access_mode"], state.access_mode)
                        self.assertIs(params["require_in_place_guard"], True)
                        self.assertIs(params["field_guard_v1"], True)
                        self.assertIsInstance(params["expected_settings_snapshot"], dict)
                completed_state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertNotIn("pending_batch", completed_state)
                self.assertEqual(completed_state["items"]["DSC2002"]["vc_uuid"], "vc-target-2")
                self.assertEqual(completed_state["items"]["DSC2002"]["status"], "applied")
                self.assertEqual(completed_state["items"]["DSC2002"]["applied_hash"], next(
                    item["recipe_hash"] for item in plan["items"] if item["stem"] == "DSC2002"
                ))

                s2002 = state.settings[completed_state["items"]["DSC2002"]["vc_uuid"]]
                self.assertAlmostEqual(s2002["Exposure2012"], 0.20, places=2)
                self.assertAlmostEqual(s2002["CropAngle"], -1.5, places=2)
                self.assertGreater(s2002["CropLeft"], 0.0)
                s2005 = state.settings[completed_state["items"]["DSC2005"]["vc_uuid"]]
                self.assertAlmostEqual(s2005["CropAngle"], 2.0, places=2)
                self.assertLess(s2005["CropRight"], 1.0)

                # Second run with no changes must be a complete no-op
                noop = execute_sync(client, plan, state_path, output_dir=exp_dir, batch_size=3)
                self.assertEqual(noop["applied_count"], 0)
                self.assertEqual(noop["exported_count"], 0)
                self.assertEqual(len(state.batch_posts), 2)

                # Changing max_file_kb with --export-only re-exports all 5 strictly under byte cap without re-applying
                capped = execute_sync(
                    client, plan, state_path, output_dir=exp_dir,
                    export_only=True, max_file_kb=120, min_quality=55,
                )
                self.assertEqual(capped["applied_count"], 0)
                self.assertEqual(capped["exported_count"], 5)
                for p_jpg in exp_dir.glob("*.jpg"):
                    self.assertLessEqual(p_jpg.stat().st_size, 120 * 1000)

                # Run contact audit with --grid on the 5 exported files (single-pass sequential workers=1)
                aud = run_audit(exp_dir, aud_dir, scenes_path=Path(seg_res["scenes_json"]), cols=3, rows=2, workers=1, grid=True)
                self.assertEqual(aud["photo_count"], 5)
                self.assertTrue(Path(aud["audit_metrics"]).is_file())
                metrics_json = json.loads(Path(aud["audit_metrics"]).read_text(encoding="utf-8"))
                self.assertEqual(metrics_json["photos"][0]["dimensions"], [720, 480])
                self.assertNotIn("_thumb", metrics_json["photos"][0])
                self.assertEqual(len(aud["audit_sheets"]), 1)
                self.assertTrue(Path(aud["audit_sheets"][0]).is_file())
            finally:
                server.shutdown()
                server.server_close()

    def test_sync_requires_exact_vc_target_without_creating_or_guessing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            # An available VC with a misleading name must not be auto-selected.
            state.add_vc("vc-unselected", "m-1", copy_name="Read-Only Copy", edit_protected=False)
            plan = _simple_sync_plan(state, target_vcs=None)
            self.assertEqual(plan["item_count"], 1)
            self.assertIsNone(plan["items"][0]["vc_uuid"])
            self.assertTrue(plan["items"][0]["requires_explicit_target"])

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                state_path = root / "sync-state.json"
                result = execute_sync(client, plan, state_path, apply_only=True)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "target_required")
                self.assertEqual(result["stems"], ["P1"])
                self.assertEqual(state.mutations, [])
                self.assertEqual(state.batch_posts, [])
                self.assertNotIn("P1", json.loads(state_path.read_text(encoding="utf-8"))["items"])
            finally:
                server.shutdown()
                server.server_close()

    def test_outer_batch_request_id_is_idempotent_at_the_bridge(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            state.add_vc("vc-1", "m-1")
            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                client.probe()
                before = client.get_develop_snapshot("vc-1")["settings"]
                outer_request_id = str(uuid.uuid4())
                nested_request_id = str(uuid.uuid4())
                payload = client.make_batch_payload([{
                    "command": "apply_candidate",
                    "params": {
                        "photo_uuid": "vc-1",
                        "settings": {"Exposure2012": 0.25},
                        "request_id": nested_request_id,
                        "expected_catalog_identity": state.catalog_identity,
                        "expected_access_mode": state.access_mode,
                        "require_in_place_guard": True,
                        "field_guard_v1": True,
                        "expected_settings_snapshot": before,
                    },
                }], outer_request_id)

                first = client.run_batch(payload, submit=True)
                duplicate = client.run_batch(payload, submit=True)
                looked_up = client.run_batch(payload, submit=False)
                self.assertEqual(first, duplicate)
                self.assertEqual(first, looked_up)
                self.assertEqual(len(state.batch_posts), 2)
                self.assertEqual(len(state.batch_requests), 1)
                self.assertEqual(state.batch_executions, [outer_request_id])
                self.assertEqual(state.apply_request_ids, [nested_request_id])
                self.assertEqual(state.mutations, ["apply:vc-1"])
                self.assertEqual(state.batch_lookup_count, 1)
            finally:
                server.shutdown()
                server.server_close()

    def test_terminal_partial_failure_skips_exports_and_retries_unexecuted_next_call(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            target_vcs = {}
            for index in range(1, 4):
                stem = f"P{index}"
                master_uuid = f"m-{index}"
                vc_uuid = f"vc-{index}"
                state.add_master(master_uuid, f"{stem}.jpg")
                state.add_vc(vc_uuid, master_uuid, copy_name="TRLR Scene")
                target_vcs[stem] = vc_uuid
            plan = _simple_sync_plan(state, target_vcs)

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                state.fail_batch_at = 2
                state_path = root / "sync-state.json"
                export_dir = root / "exports"
                first = execute_sync(client, plan, state_path, output_dir=export_dir, batch_size=3)
                self.assertFalse(first["ok"])
                self.assertEqual(first["status"], "failed_reconciled")
                self.assertEqual(first["failed_stems"], ["P2", "P3"])
                self.assertEqual(first["needs_review_stems"], ["P2"])
                self.assertEqual(first["exported_count"], 1)
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertNotIn("pending_batch", saved)
                self.assertEqual(saved["last_batch"]["status"], "failed_reconciled")
                self.assertEqual(saved["last_batch"]["failed_at_index"], 2)
                self.assertEqual(saved["items"]["P1"]["status"], "applied")
                self.assertEqual(saved["items"]["P1"]["applied_hash"], plan["items"][0]["recipe_hash"])
                self.assertEqual(saved["items"]["P2"]["status"], "needs_review")
                self.assertNotIn("applied_hash", saved["items"]["P2"])
                self.assertEqual(saved["items"]["P3"]["status"], "batch_failed_before_entry")
                self.assertNotIn("applied_hash", saved["items"]["P3"])
                self.assertTrue((export_dir / "P1.jpg").is_file())
                self.assertFalse((export_dir / "P2.jpg").exists())
                self.assertFalse((export_dir / "P3.jpg").exists())
                self.assertNotIn("export:vc-2", state.mutations)
                self.assertNotIn("export:vc-3", state.mutations)
                self.assertEqual(len(state.apply_request_ids), 1)
                self.assertEqual(len(state.batch_posts), 1)

                # Export-only modes must not turn an unexecuted or review-blocked
                # VC into an apparently successful export for this recipe.
                for label, options in (
                    ("export-only", {"export_only": True}),
                    ("force-reexport", {"export_only": True, "force_reexport": True}),
                ):
                    mode_dir = root / label
                    blocked_export = execute_sync(
                        client, plan, state_path, output_dir=mode_dir, **options,
                    )
                    self.assertFalse(blocked_export["ok"])
                    self.assertEqual(blocked_export["status"], "needs_review")
                    self.assertEqual(blocked_export["unverified_export_stems"], ["P2", "P3"])
                    self.assertEqual(blocked_export["exported_count"], 1)
                    self.assertTrue((mode_dir / "P1.jpg").is_file())
                    self.assertFalse((mode_dir / "P2.jpg").exists())
                    self.assertFalse((mode_dir / "P3.jpg").exists())
                    self.assertNotIn("export:vc-2", state.mutations)
                    self.assertNotIn("export:vc-3", state.mutations)

                retry = execute_sync(client, plan, state_path, output_dir=export_dir, batch_size=3)
                self.assertFalse(retry["ok"])
                self.assertEqual(retry["status"], "needs_review")
                self.assertEqual(retry["needs_review_stems"], ["P2"])
                self.assertEqual(retry["applied_count"], 1)
                self.assertEqual(retry["exported_count"], 1)
                self.assertEqual(len(state.batch_posts), 2)
                self.assertEqual(len(state.batch_executions), 2)
                self.assertEqual(len(state.apply_request_ids), 2)
                retry_entry = state.batch_posts[-1]["params"]["commands"][0]
                self.assertEqual(retry_entry["params"]["photo_uuid"], "vc-3")
                self.assertTrue((export_dir / "P3.jpg").is_file())
                self.assertNotIn("export:vc-2", state.mutations)
            finally:
                server.shutdown()
                server.server_close()

    def test_conflict_blocks_same_recipe_and_force_or_recipe_change_replans(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            state.add_vc("vc-1", "m-1", copy_name="Working Copy")
            targets = {"P1": "vc-1"}
            plan = _simple_sync_plan(state, targets, exposure=0.25)
            state.conflict_on_apply_for.add("vc-1")

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                state_path = root / "sync-state.json"
                conflict = execute_sync(client, plan, state_path, apply_only=True)
                self.assertFalse(conflict["ok"])
                self.assertEqual(conflict["status"], "conflict")
                conflict_state = json.loads(state_path.read_text(encoding="utf-8"))
                first_request_id = conflict_state["items"]["P1"]["conflict_request_id"]
                self.assertEqual(conflict_state["items"]["P1"]["conflict_recipe_hash"], plan["items"][0]["recipe_hash"])
                self.assertEqual(len(state.batch_posts), 1)

                ordinary_retry = execute_sync(client, plan, state_path, apply_only=True)
                self.assertFalse(ordinary_retry["ok"])
                self.assertEqual(ordinary_retry["status"], "conflict_blocked")
                self.assertEqual(ordinary_retry["conflict_blocked_stems"], ["P1"])
                self.assertEqual(len(state.batch_posts), 1)
                self.assertEqual(state.mutations, [])

                state.conflict_on_apply_for.clear()
                changed_recipe = _simple_sync_plan(state, targets, exposure=0.5)
                changed = execute_sync(client, changed_recipe, state_path, apply_only=True)
                self.assertTrue(changed["ok"])
                self.assertEqual(changed["applied_count"], 1)
                self.assertEqual(len(state.batch_posts), 2)
                changed_request_id = state.batch_posts[-1]["params"]["request_id"]
                self.assertNotEqual(changed_request_id, first_request_id)
                after_changed = json.loads(state_path.read_text(encoding="utf-8"))["items"]["P1"]
                self.assertNotIn("conflict_recipe_hash", after_changed)
                self.assertEqual(after_changed["status"], "applied")
                self.assertEqual(after_changed["applied_hash"], changed_recipe["items"][0]["recipe_hash"])

                forced = execute_sync(client, changed_recipe, state_path, apply_only=True, force_reapply=True)
                self.assertTrue(forced["ok"])
                self.assertEqual(forced["applied_count"], 1)
                self.assertEqual(len(state.batch_posts), 3)
                self.assertNotEqual(state.batch_posts[-1]["params"]["request_id"], changed_request_id)
                self.assertAlmostEqual(state.settings["vc-1"]["Exposure2012"], 0.5)
            finally:
                server.shutdown()
                server.server_close()

    def test_interrupted_mismatch_blocks_same_vc_until_forced_after_fresh_review(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            state.add_vc("vc-1", "m-1", copy_name="Working Copy")
            targets = {"P1": "vc-1"}
            original_plan = _simple_sync_plan(state, targets, exposure=0.25)
            changed_plan = _simple_sync_plan(state, targets, exposure=0.5)
            state.interrupt_batch_once = True

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                state_path = root / "sync-state.json"
                interrupted = execute_sync(client, original_plan, state_path, apply_only=True)
                self.assertFalse(interrupted["ok"])
                self.assertEqual(interrupted["status"], "needs_review")
                self.assertEqual(interrupted["needs_review_stems"], ["P1"])
                interrupted_state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(interrupted_state["items"]["P1"]["needs_review_vc_uuid"], "vc-1")
                self.assertNotIn("applied_hash", interrupted_state["items"]["P1"])
                self.assertEqual(len(state.batch_posts), 1)

                changed_without_review = execute_sync(client, changed_plan, state_path, apply_only=True)
                self.assertFalse(changed_without_review["ok"])
                self.assertEqual(changed_without_review["status"], "needs_review")
                self.assertEqual(changed_without_review["needs_review_stems"], ["P1"])
                self.assertEqual(len(state.batch_posts), 1)
                self.assertEqual(state.mutations, [])

                # Explicitly reapplying after a fresh visual review may use a new job.
                resumed = execute_sync(
                    client, changed_plan, state_path, apply_only=True, force_reapply=True,
                )
                self.assertTrue(resumed["ok"])
                self.assertEqual(resumed["applied_count"], 1)
                self.assertEqual(len(state.batch_posts), 2)
                self.assertAlmostEqual(state.settings["vc-1"]["Exposure2012"], 0.5)
                final_item = json.loads(state_path.read_text(encoding="utf-8"))["items"]["P1"]
                self.assertNotIn("needs_review_vc_uuid", final_item)
                self.assertEqual(final_item["applied_hash"], changed_plan["items"][0]["recipe_hash"])
            finally:
                server.shutdown()
                server.server_close()

    def test_matching_interrupted_readback_clears_old_review_block_for_export_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            state.add_vc("vc-1", "m-1", copy_name="Working Copy")
            state.settings["vc-1"]["Exposure2012"] = 0.25
            plan = _simple_sync_plan(state, {"P1": "vc-1"}, exposure=0.25)
            recipe_hash = plan["items"][0]["recipe_hash"]
            request_id = str(uuid.uuid4())
            state_path = root / "sync-state.json"
            state_path.write_text(json.dumps({
                "schema_version": "sync-state-v1",
                "binding": {
                    "catalog_identity": state.catalog_identity,
                    "access_mode": state.access_mode,
                },
                "items": {
                    "P1": {
                        "master_uuid": "m-1",
                        "vc_uuid": "vc-1",
                        "target_selected_explicitly": True,
                        "status": "needs_review",
                        "needs_review_recipe_hash": "older-recipe",
                        "needs_review_vc_uuid": "vc-1",
                    },
                },
                "pending_batch": {
                    "kind": "sync",
                    "request_id": request_id,
                    "status": "interrupted",
                    "payload": {"params": {
                        "expected_catalog_identity": state.catalog_identity,
                        "expected_access_mode": state.access_mode,
                    }},
                    "entries": [{
                        "stem": "P1",
                        "master_uuid": "m-1",
                        "vc_uuid": "vc-1",
                        "recipe_hash": recipe_hash,
                        "settings": {"Exposure2012": 0.25},
                    }],
                },
            }), encoding="utf-8")

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                result = execute_sync(
                    client, plan, state_path,
                    output_dir=root / "exports", export_only=True,
                )
                self.assertTrue(result["ok"])
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["matched_current_stems"], ["P1"])
                self.assertEqual(result["unverified_export_stems"], [])
                self.assertEqual(result["exported_count"], 1)
                self.assertTrue((root / "exports" / "P1.jpg").is_file())
                final_item = json.loads(state_path.read_text(encoding="utf-8"))["items"]["P1"]
                self.assertEqual(final_item["matched_current_recipe_hash"], recipe_hash)
                self.assertNotIn("needs_review_vc_uuid", final_item)
                self.assertNotIn("pending_batch", json.loads(state_path.read_text(encoding="utf-8")))
            finally:
                server.shutdown()
                server.server_close()

    def test_readback_mismatch_never_commits_applied_hash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            state.add_vc("vc-1", "m-1", copy_name="Working Copy")
            plan = _simple_sync_plan(state, {"P1": "vc-1"}, exposure=0.25, contrast=7)
            state.readback_override_after_apply["vc-1"] = {"Exposure2012": -0.75}

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                state_path = root / "sync-state.json"
                result = execute_sync(client, plan, state_path, apply_only=True)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "needs_review")
                self.assertEqual(result["needs_review_stems"], ["P1"])
                item_state = json.loads(state_path.read_text(encoding="utf-8"))["items"]["P1"]
                self.assertEqual(item_state["status"], "needs_review")
                self.assertEqual(item_state["needs_review_vc_uuid"], "vc-1")
                self.assertNotIn("applied_hash", item_state)
                self.assertEqual(item_state["readback_mismatches"], [{
                    "key": "Exposure2012",
                    "requested": 0.25,
                    "actual": -0.75,
                }])
            finally:
                server.shutdown()
                server.server_close()

    def test_state_file_rejects_a_different_catalog_or_access_mode(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            state.add_vc("vc-1", "m-1")
            plan = _simple_sync_plan(state, {"P1": "vc-1"})

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                state_path = root / "sync-state.json"
                completed = execute_sync(client, plan, state_path, apply_only=True)
                self.assertTrue(completed["ok"])
                original_mutations = list(state.mutations)
                original_post_count = len(state.batch_posts)

                other_catalog = LrOpsBridgeClient(
                    base=client.base,
                    catalog_identity="catalog-md5-v1:other",
                    access_mode=state.access_mode,
                    config_path=root / "missing-config.json",
                )
                with self.assertRaisesRegex(LrOpsError, "Catalog identity mismatch"):
                    execute_sync(other_catalog, plan, state_path, apply_only=True)

                other_mode = LrOpsBridgeClient(
                    base=client.base,
                    catalog_identity=state.catalog_identity,
                    access_mode="safe",
                    config_path=root / "missing-config.json",
                )
                with self.assertRaisesRegex(LrOpsError, "different Lightroom Catalog or access mode"):
                    execute_sync(other_mode, plan, state_path, apply_only=True)

                self.assertEqual(state.mutations, original_mutations)
                self.assertEqual(len(state.batch_posts), original_post_count)
            finally:
                server.shutdown()
                server.server_close()

    def test_discover_and_load_tonerelay_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            explicit_cfg = root / "explicit.json"
            explicit_cfg.write_text(json.dumps({
                "targets": {
                    "active": "main",
                    "targets": [{"id": "main", "base": "http://127.0.0.1:18888/", "token": "tok-exp", "access_mode": "apply_write", "catalog_identity": "cat-exp"}],
                }
            }), encoding="utf-8")

            env_cfg = root / "env_config.json"
            env_cfg.write_text(json.dumps({
                "targets": {
                    "active": "env1",
                    "targets": [{"id": "env1", "base": "http://127.0.0.1:19999", "token": "tok-env", "access_mode": "apply_write", "catalog_identity": "cat-env"}],
                }
            }), encoding="utf-8")

            data_root = root / "app_data"
            (data_root / "workbench").mkdir(parents=True)
            (data_root / "workbench" / "config.json").write_text(json.dumps({
                "targets": {
                    "active": "dr",
                    "targets": [{"id": "dr", "base": "http://127.0.0.1:17788", "token": "tok-dr"}],
                }
            }), encoding="utf-8")

            # Explicit config wins over env vars
            with mock.patch.dict(os.environ, {"TONERELAY_CONFIG": str(env_cfg)}, clear=False):
                self.assertEqual(discover_tonerelay_config(explicit_cfg), explicit_cfg)
                loaded = load_tonerelay_config(explicit_cfg)
                self.assertEqual(loaded["base"], "http://127.0.0.1:18888")
                self.assertEqual(loaded["token"], "tok-exp")
                self.assertEqual(loaded["catalog_identity"], "cat-exp")

                # Explicit non-existent path must NOT leak env config
                missing = root / "does_not_exist.json"
                self.assertIsNone(discover_tonerelay_config(missing))
                with self.assertRaisesRegex(LrOpsError, "Explicit ToneRelay config path does not exist"):
                    load_tonerelay_config(missing)

            # TONERELAY_CONFIG env discovery
            with mock.patch.dict(os.environ, {"TONERELAY_CONFIG": str(env_cfg)}, clear=True):
                self.assertEqual(discover_tonerelay_config(), env_cfg)
                loaded_env = load_tonerelay_config()
                self.assertEqual(loaded_env["token"], "tok-env")

            # TONERELAY_DATA_ROOT env discovery
            with mock.patch.dict(os.environ, {"TONERELAY_DATA_ROOT": str(data_root)}, clear=True):
                self.assertEqual(discover_tonerelay_config(), data_root / "workbench" / "config.json")
                loaded_dr = load_tonerelay_config()
                self.assertEqual(loaded_dr["base"], "http://127.0.0.1:17788")
                self.assertEqual(loaded_dr["token"], "tok-dr")

            # Empty environment without HOME/USERPROFILE must fall back cleanly instead of raising
            empty_cwd = root / "empty_cwd"
            empty_cwd.mkdir()
            prev_cwd = os.getcwd()
            try:
                os.chdir(empty_cwd)
                with mock.patch("scene_batch.lrops_client._safe_home", return_value=None):
                    with mock.patch.dict(os.environ, {
                        "LROPS_BASE": "http://127.0.0.1:17799/",
                        "LR_XMP_MIMIC_LOCAL_TOKEN": "tok-fb",
                    }, clear=True):
                        self.assertIsNone(discover_tonerelay_config())
                        fb_env = load_tonerelay_config()
                        self.assertEqual(fb_env["base"], "http://127.0.0.1:17799")
                        self.assertEqual(fb_env["token"], "tok-fb")
                        self.assertIsNone(fb_env["catalog_identity"])
                        self.assertIsNone(fb_env["access_mode"])

                    with mock.patch.dict(os.environ, {}, clear=True):
                        self.assertIsNone(discover_tonerelay_config())
                        fb_empty = load_tonerelay_config()
                        self.assertEqual(fb_empty["base"], "http://127.0.0.1:17777")
                        self.assertIsNone(fb_empty["token"])
                        self.assertIsNone(fb_empty["catalog_identity"])
                        self.assertIsNone(fb_empty["access_mode"])
            finally:
                os.chdir(prev_cwd)

            bad_configs = [
                {
                    "targets": {
                        "active": "missing",
                        "targets": [{"id": "other", "base": "http://127.0.0.1:1"}],
                    }
                },
                {
                    "targets": {
                        "active": "duplicate",
                        "targets": [
                            {"id": "duplicate", "base": "http://127.0.0.1:1"},
                            {"id": "duplicate", "base": "http://127.0.0.1:2"},
                        ],
                    }
                },
                {"targets": {"targets": []}},
                {},
            ]
            for index, value in enumerate(bad_configs):
                bad_target_cfg = root / f"bad-target-{index}.json"
                bad_target_cfg.write_text(json.dumps(value), encoding="utf-8")
                with mock.patch.dict(os.environ, {"LROPS_BASE": "http://127.0.0.1:17777"}, clear=False):
                    with self.assertRaisesRegex(LrOpsError, "resolves to"):
                        load_tonerelay_config(bad_target_cfg)
                    with self.assertRaisesRegex(LrOpsError, "resolves to"):
                        LrOpsBridgeClient(config_path=bad_target_cfg)

    def test_discover_managed_install_root_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            managed = home / "Library" / "Application Support" / "ToneRelay"
            managed.mkdir(parents=True)
            (managed / "config.json").write_text(json.dumps({
                "targets": {
                    "active": "managed",
                    "targets": [{
                        "id": "managed", "base": "http://127.0.0.1:28881",
                        "token": "tok-managed", "consent": "managed",
                        "catalog_identity": "cat-managed",
                    }],
                }
            }), encoding="utf-8")

            # A stale legacy layout and a CWD config must never win over the
            # managed install root when --config is omitted.
            legacy = managed / "workbench"
            legacy.mkdir()
            (legacy / "config.json").write_text(json.dumps({
                "targets": {
                    "active": "legacy",
                    "targets": [{"id": "legacy", "base": "http://127.0.0.1:28882",
                                 "token": "tok-legacy", "catalog_identity": "cat-legacy"}],
                }
            }), encoding="utf-8")
            cwd = root / "cwd"
            (cwd / "data" / "workbench").mkdir(parents=True)
            (cwd / "data" / "workbench" / "config.json").write_text(json.dumps({
                "targets": {
                    "active": "cwd",
                    "targets": [{"id": "cwd", "base": "http://127.0.0.1:28883",
                                 "token": "tok-cwd", "catalog_identity": "cat-cwd"}],
                }
            }), encoding="utf-8")

            prev_cwd = os.getcwd()
            try:
                os.chdir(cwd)
                with mock.patch("scene_batch.lrops_client._safe_home", return_value=home), \
                        mock.patch("scene_batch.lrops_client.sys.platform", "darwin"), \
                        mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(discover_tonerelay_config(), managed / "config.json")
                    loaded = load_tonerelay_config()
                    self.assertEqual(loaded["base"], "http://127.0.0.1:28881")
                    self.assertEqual(loaded["token"], "tok-managed")
                    self.assertEqual(loaded["catalog_identity"], "cat-managed")
            finally:
                os.chdir(prev_cwd)

            # TONERELAY_CONFIG is the managed launcher's exact locator. If it is
            # broken, discovery must fail instead of silently choosing the CWD
            # or legacy Target/Catalog.
            with mock.patch("scene_batch.lrops_client._safe_home", return_value=home), \
                    mock.patch("scene_batch.lrops_client.sys.platform", "darwin"), \
                    mock.patch.dict(os.environ, {
                        "TONERELAY_CONFIG": str(root / "missing-config.json"),
                    }, clear=True):
                with self.assertRaisesRegex(LrOpsError, "refusing to fall back"):
                    discover_tonerelay_config()
                with self.assertRaisesRegex(LrOpsError, "refusing to fall back"):
                    load_tonerelay_config()

    def test_codex_plugin_bundles_startup_skill_and_scene_batch_scripts(self):
        plugin_script = PLUGIN_DIR / "scripts" / "tonerelay_codex_plugin.py"
        spec = importlib.util.spec_from_file_location("codex_plugin_for_scene_batch_test", plugin_script)
        plugin = importlib.util.module_from_spec(spec)
        # This test does not exercise the optional TOML client-config path, so keep the
        # fixture importable on the system Python 3.9 runner where tomllib is not in stdlib.
        if "tomllib" in sys.modules:
            spec.loader.exec_module(plugin)
        else:
            with mock.patch.dict(sys.modules, {"tomllib": mock.MagicMock()}):
                spec.loader.exec_module(plugin)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source"
            destination = root / "marketplace"
            runtime = root / "runtime"
            python_exe = runtime / "active" / ".venv" / "Scripts" / "python.exe"
            python_exe.parent.mkdir(parents=True)
            python_exe.write_bytes(b"interpreter")

            manifest = source / ".codex-plugin" / "plugin.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(
                json.dumps({"name": plugin.NAME, "skills": "./skills/", "mcpServers": "./.mcp.json"}),
                encoding="utf-8",
            )
            (source / ".mcp.json").write_text('{"command":"/bin/sh"}', encoding="utf-8")
            (source / "scripts").mkdir()
            (source / "scripts" / "control.py").write_text("print('control')", encoding="utf-8")

            shutil.copytree(PLUGIN_DIR / "skills" / plugin.NAME, source / "skills" / plugin.NAME)
            shutil.copytree(
                SCRIPTS_ROOT / "scene_batch",
                source / "scripts" / "scene_batch",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            pycache = source / "scripts" / "scene_batch" / "__pycache__"
            pycache.mkdir(parents=True, exist_ok=True)
            (pycache / "dummy.pyc").write_bytes(b"cache")

            with mock.patch.object(plugin.bootstrap, "IS_WINDOWS", True):
                report = plugin.prepare(source, destination, runtime)

            self.assertEqual(report["status"], "prepared")
            package = destination / "plugins" / plugin.NAME
            self.assertEqual(list((package / "skills").rglob("SKILL.md")),
                             [package / "skills" / plugin.NAME / "SKILL.md"])
            self.assertTrue((package / "scripts" / "scene_batch" / "cli.py").is_file())
            self.assertFalse((package / "scripts" / "scene_batch" / "__pycache__").exists())

    def test_reset_curves_preferred_anchor_apply_anchor_and_progress(self):
        linear = [0, 0, 255, 255]
        master = {
            "Exposure2012": 0.0,
            "ToneCurvePV2012": linear,
            "ToneCurvePV2012Red": linear,
            "ToneCurvePV2012Green": linear,
            "ToneCurvePV2012Blue": linear,
        }
        anchor = dict(master, Exposure2012=0.25, WhiteBalance="Custom", Temperature=4500, Tint=10)
        recipe_reset = extract_recipe_diff(anchor, master, reset_curves=True)
        self.assertEqual(recipe_reset["ToneCurvePV2012Red"], linear)
        self.assertEqual(recipe_reset["ToneCurvePV2012Blue"], linear)
        recipe_omit = extract_recipe_diff(anchor, master, reset_curves=False)
        self.assertNotIn("ToneCurvePV2012Red", recipe_omit)

        photos = [
            {"stem": f"P{i:02d}", "neutral_a": 0.0, "neutral_b": 0.0, "neutral_l": 50.0,
             "median_l": 50.0, "clip_high_pct": 0.0, "clip_low_pct": 0.0, "sharpness": 100.0 if i == 0 else 50.0}
            for i in range(4)
        ]
        scenes = [{"scene_id": "S01", "stems": [p["stem"] for p in photos]}]
        pick_anchors_and_outliers(scenes, photos, preferred_stems={"P02", "P03"})
        self.assertIn(scenes[0]["anchor_stem"], {"P02", "P03"})
        self.assertTrue(scenes[0]["anchor_in_preferred"])
        self.assertEqual(scenes[0]["preferred_count"], 2)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            img_dir = root / "in"
            seg_dir = root / "seg"
            exp_dir = root / "exp"
            img_dir.mkdir()
            for idx in range(1, 3):
                arr = np.full((120, 180, 3), 140, dtype=np.uint8)
                Image.fromarray(arr).save(img_dir / f"DSC300{idx}.jpg", quality=92)

            state = _MockBridgeState(root)
            state.add_master("m-1", "DSC3001.jpg", flag="pick", width=180, height=120)
            state.add_master("m-2", "DSC3002.jpg", flag="pick", width=180, height=120)
            state.settings["m-1"]["ToneCurvePV2012Red"] = linear
            state.settings["m-2"]["ToneCurvePV2012Red"] = linear
            state.add_vc(
                "vc-1",
                "m-1",
                copy_name="TRLR Anchor",
                settings={"WhiteBalance": "As Shot", "Exposure2012": 0.0, "ToneCurvePV2012Red": [0, 0, 128, 138, 255, 255]},
            )
            state.add_vc("vc-2", "m-2", copy_name="Read-Only Copy", edit_protected=False)
            state.settings["vc-1"].pop("Temperature", None)
            state.settings["vc-1"].pop("Tint", None)
            mock_config = _write_mock_config(state, root / "mock-config.json")

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                client = LrOpsBridgeClient(
                    base=f"http://127.0.0.1:{port}",
                    token=None,
                    catalog_identity=state.catalog_identity,
                    access_mode="full",
                    config_path=mock_config,
                )
                render_jpg = root / "anchor_preview.jpg"
                anchor_request_id = str(uuid.uuid4())
                anchor_state_path = root / "anchor_state.json"
                app_res = apply_anchor_settings(
                    client,
                    {"Temperature": 4800, "Tint": 12, "Exposure2012": 0.2, "ToneCurvePV2012Red": linear},
                    vc_uuid="vc-1",
                    request_id=anchor_request_id,
                    state_path=anchor_state_path,
                    render_path=render_jpg,
                    render_max_edge=600,
                )
                self.assertTrue(app_res["ok"])
                self.assertEqual(app_res["request_id"], anchor_request_id)
                self.assertEqual(Path(app_res["state_path"]), anchor_state_path)
                self.assertEqual(app_res["white_balance"], "Custom")
                self.assertEqual(app_res["mismatches_count"], 0)
                self.assertTrue(render_jpg.is_file())
                anchor_state = json.loads(Path(app_res["state_path"]).read_text(encoding="utf-8"))
                self.assertEqual(anchor_state["pending_batch"]["request_id"], app_res["request_id"])
                nested = anchor_state["pending_batch"]["payload"]["params"]["commands"][0]["params"]
                self.assertEqual(nested["expected_catalog_identity"], state.catalog_identity)
                self.assertEqual(nested["expected_access_mode"], state.access_mode)
                self.assertIs(nested["require_in_place_guard"], True)
                self.assertIs(nested["field_guard_v1"], True)
                self.assertIsInstance(nested["expected_settings_snapshot"], dict)

                seg = run_segmentation(img_dir, seg_dir, window=1, min_segment=1, workers=1, preferred_stems={"DSC3001"})
                scenes_doc = json.loads(Path(seg["scenes_json"]).read_text(encoding="utf-8"))
                self.assertEqual(scenes_doc["scenes"][0]["anchor_stem"], "DSC3001")

                recipes = read_anchors_from_lightroom(client, scenes_doc, {"S01": "vc-1"})
                self.assertEqual(recipes["scenes"]["S01"]["settings"]["ToneCurvePV2012Red"], linear)

                plan = build_sync_plan(
                    scenes_doc,
                    recipes,
                    list(state.photos.values()),
                    flag_filter="pick",
                    target_vcs={"DSC3001": "vc-1", "DSC3002": "vc-2"},
                )
                progress_buf = io.StringIO()
                state_path = root / "sync_state.json"
                sync_res = execute_sync(client, plan, state_path, output_dir=exp_dir, progress_stream=progress_buf)
                self.assertEqual(sync_res["exported_count"], 2)
                self.assertIn("[scene_batch sync] phase=apply", progress_buf.getvalue())
                self.assertIn("[scene_batch sync] phase=export", progress_buf.getvalue())
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["progress"]["phase"], "done")
                self.assertEqual(saved["progress"]["done"], 2)
            finally:
                server.shutdown()
                server.server_close()


    def test_export_job_id_is_persisted_and_resumed_without_resubmission(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            state.add_vc("vc-1", "m-1", copy_name="TRLR Scene")
            plan = _simple_sync_plan(state, {"P1": "vc-1"})

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                state_path = root / "sync-state.json"
                export_dir = root / "exports"
                state.fail_job_poll_once = True
                first = execute_sync(client, plan, state_path, output_dir=export_dir)
                self.assertFalse(first["ok"])
                self.assertEqual(first["status"], "partial")
                self.assertEqual(first["failed_stems"], ["P1"])
                self.assertEqual(first["export_failed_stems"], ["P1"])
                self.assertEqual(first["exported_count"], 0)

                saved = json.loads(state_path.read_text(encoding="utf-8"))
                job_id = saved["items"]["P1"]["export_job_id"]
                self.assertEqual(saved["items"]["P1"]["status"], "export_failed")
                self.assertNotIn("exported_hash", saved["items"]["P1"])
                self.assertEqual(len(state.export_posts), 1)

                second = execute_sync(client, plan, state_path, output_dir=export_dir)
                self.assertTrue(second["ok"])
                self.assertEqual(second["status"], "completed")
                self.assertEqual(second["exported_count"], 1)
                self.assertEqual(len(state.export_posts), 1)
                resumed = json.loads(state_path.read_text(encoding="utf-8"))["items"]["P1"]
                self.assertEqual(resumed["status"], "applied")
                self.assertNotIn("export_job_id", resumed)
                self.assertEqual(resumed["export"]["resumed_job_id"], job_id)
                self.assertTrue((export_dir / "P1.jpg").is_file())
            finally:
                server.shutdown()
                server.server_close()

    def test_export_resume_reexports_only_when_the_saved_job_is_lost(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            state.add_vc("vc-1", "m-1", copy_name="TRLR Scene")
            plan = _simple_sync_plan(state, {"P1": "vc-1"})

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                state_path = root / "sync-state.json"
                export_dir = root / "exports"
                state.fail_job_poll_once = True
                execute_sync(client, plan, state_path, output_dir=export_dir)
                job_id = json.loads(state_path.read_text(encoding="utf-8"))["items"]["P1"]["export_job_id"]
                del state.jobs[job_id]

                retry = execute_sync(client, plan, state_path, output_dir=export_dir)
                self.assertTrue(retry["ok"])
                self.assertEqual(retry["exported_count"], 1)
                self.assertEqual(len(state.export_posts), 2)
                self.assertTrue((export_dir / "P1.jpg").is_file())
            finally:
                server.shutdown()
                server.server_close()

    def test_export_resume_reexports_only_when_the_saved_job_failed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            state.add_vc("vc-1", "m-1", copy_name="TRLR Scene")
            plan = _simple_sync_plan(state, {"P1": "vc-1"})

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                state_path = root / "sync-state.json"
                export_dir = root / "exports"
                state.fail_job_poll_once = True
                execute_sync(client, plan, state_path, output_dir=export_dir)
                job_id = json.loads(state_path.read_text(encoding="utf-8"))["items"]["P1"]["export_job_id"]
                state.jobs[job_id]["status"] = "failed"
                state.jobs[job_id]["result"] = {
                    "ok": False, "error": "export_preview: render_failed",
                }

                retry = execute_sync(client, plan, state_path, output_dir=export_dir)
                self.assertTrue(retry["ok"])
                self.assertEqual(retry["exported_count"], 1)
                self.assertEqual(len(state.export_posts), 2)
                self.assertTrue((export_dir / "P1.jpg").is_file())
            finally:
                server.shutdown()
                server.server_close()

    def test_export_failures_are_isolated_per_item(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            for index in (1, 2):
                state.add_master(f"m-{index}", f"P{index}.jpg")
                state.add_vc(f"vc-{index}", f"m-{index}", copy_name="TRLR Scene")
            plan = _simple_sync_plan(state, {"P1": "vc-1", "P2": "vc-2"})

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                state_path = root / "sync-state.json"
                export_dir = root / "exports"
                state.fail_export_for.add("vc-2")
                result = execute_sync(client, plan, state_path, output_dir=export_dir)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["failed_stems"], ["P2"])
                self.assertEqual(result["export_failed_stems"], ["P2"])
                self.assertEqual(result["exported_count"], 1)
                self.assertTrue((export_dir / "P1.jpg").is_file())
                self.assertFalse((export_dir / "P2.jpg").exists())
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["items"]["P2"]["status"], "export_failed")
                self.assertIn("render_failed", saved["items"]["P2"]["export_error"])
                self.assertIn("exported_hash", saved["items"]["P1"])
                self.assertEqual(len(state.export_posts), 2)

                state.fail_export_for.clear()
                retry = execute_sync(client, plan, state_path, output_dir=export_dir)
                self.assertTrue(retry["ok"])
                self.assertEqual(retry["exported_count"], 1)
                self.assertEqual(len(state.export_posts), 3)
                self.assertEqual(
                    sum(1 for post in state.export_posts
                        if post["params"]["photo_uuid"] == "vc-1"),
                    1,
                )
                self.assertTrue((export_dir / "P1.jpg").is_file())
                self.assertTrue((export_dir / "P2.jpg").is_file())
            finally:
                server.shutdown()
                server.server_close()

    def _start_pending_export(self, root: Path):
        state = _MockBridgeState(root)
        state.add_master("m-1", "P1.jpg")
        state.add_vc("vc-1", "m-1", copy_name="TRLR Scene")
        plan = _simple_sync_plan(state, {"P1": "vc-1"})
        server, client = _start_mock_bridge(state, root / "missing-config.json")
        state_path = root / "sync-state.json"
        export_dir = root / "exports"
        state.fail_job_poll_once = True
        execute_sync(client, plan, state_path, output_dir=export_dir)
        job_id = json.loads(state_path.read_text(encoding="utf-8"))["items"]["P1"]["export_job_id"]
        return state, client, plan, state_path, export_dir, server, job_id

    def test_interrupted_export_is_distinct_and_recovered_without_write_replay(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, client, plan, state_path, export_dir, server, job_id = self._start_pending_export(root)
            try:
                state.jobs[job_id]["status"] = "interrupted"

                with self.assertRaises(JobInterrupted) as caught:
                    client.resume_export(job_id)
                self.assertEqual(caught.exception.job_id, job_id)
                self.assertEqual(caught.exception.job_status, "interrupted")

                retry = execute_sync(client, plan, state_path, output_dir=export_dir)
                self.assertTrue(retry["ok"])
                self.assertEqual(retry["exported_count"], 1)
                self.assertEqual(len(state.export_posts), 2)
                # Only the export job is replaced; Catalog writes are never replayed.
                self.assertEqual(len(state.batch_posts), 1)
                self.assertEqual(len(state.apply_request_ids), 1)
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                abandoned = saved["items"]["P1"]["export_abandoned_jobs"]
                self.assertEqual(abandoned[0]["job_id"], job_id)
                self.assertEqual(abandoned[0]["job_status"], "interrupted")
                self.assertIn("interrupted", abandoned[0]["reason"])
                self.assertTrue((export_dir / "P1.jpg").is_file())
            finally:
                server.shutdown()
                server.server_close()

    def test_resumed_export_without_output_ref_is_replaced(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, client, plan, state_path, export_dir, server, job_id = self._start_pending_export(root)
            try:
                state.jobs[job_id]["result"]["data"] = {}

                retry = execute_sync(client, plan, state_path, output_dir=export_dir)
                self.assertTrue(retry["ok"])
                self.assertEqual(len(state.export_posts), 2)
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                abandoned = saved["items"]["P1"]["export_abandoned_jobs"]
                self.assertEqual(abandoned[0]["job_id"], job_id)
                self.assertEqual(abandoned[0]["job_status"], "done")
                self.assertIn("without output_ref", abandoned[0]["reason"])
                self.assertTrue((export_dir / "P1.jpg").is_file())
            finally:
                server.shutdown()
                server.server_close()

    def test_resumed_export_with_empty_output_is_replaced(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, client, plan, state_path, export_dir, server, job_id = self._start_pending_export(root)
            try:
                state.outputs[job_id] = b""

                retry = execute_sync(client, plan, state_path, output_dir=export_dir)
                self.assertTrue(retry["ok"])
                self.assertEqual(len(state.export_posts), 2)
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                abandoned = saved["items"]["P1"]["export_abandoned_jobs"]
                self.assertEqual(abandoned[0]["job_id"], job_id)
                self.assertIn("empty output", abandoned[0]["reason"])
                self.assertTrue((export_dir / "P1.jpg").is_file())
            finally:
                server.shutdown()
                server.server_close()

    def test_force_reexport_submits_a_new_job_instead_of_resuming(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, client, plan, state_path, export_dir, server, job_id = self._start_pending_export(root)
            try:
                retry = execute_sync(
                    client, plan, state_path, output_dir=export_dir, force_reexport=True,
                )
                self.assertTrue(retry["ok"])
                self.assertEqual(len(state.export_posts), 2)
                self.assertEqual(state.jobs[job_id]["status"], "done")
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                abandoned = saved["items"]["P1"]["export_abandoned_jobs"]
                self.assertEqual(abandoned[0]["job_id"], job_id)
                self.assertIn("force_reexport", abandoned[0]["reason"])
                self.assertTrue((export_dir / "P1.jpg").is_file())
            finally:
                server.shutdown()
                server.server_close()

    def test_transient_resume_poll_failure_keeps_the_original_job(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, client, plan, state_path, export_dir, server, job_id = self._start_pending_export(root)
            try:
                state.fail_job_poll_once = True

                retry = execute_sync(client, plan, state_path, output_dir=export_dir)
                self.assertFalse(retry["ok"])
                self.assertEqual(retry["status"], "partial")
                self.assertEqual(retry["export_errors"]["P1"]["type"], "LrOpsError")
                self.assertEqual(len(state.export_posts), 1)
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["items"]["P1"]["export_job_id"], job_id)
                self.assertNotIn("export_abandoned_jobs", saved["items"]["P1"])
            finally:
                server.shutdown()
                server.server_close()

    def test_cli_force_reexport_reaches_execute_sync(self):
        from scene_batch import cli as scene_batch_cli

        with tempfile.TemporaryDirectory() as td:
            plan_path = Path(td) / "plan.json"
            plan_path.write_text(json.dumps({"items": []}), encoding="utf-8")
            args = [
                "sync", "--plan", str(plan_path),
                "--state", str(Path(td) / "sync-state.json"), "--dry-run",
            ]
            with mock.patch("scene_batch.cli.execute_sync", return_value={"ok": True}) as run, \
                    mock.patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(scene_batch_cli.main(args), 0)
            self.assertIs(run.call_args.kwargs["force_reexport"], False)

            with mock.patch("scene_batch.cli.execute_sync", return_value={"ok": True}) as run, \
                    mock.patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(scene_batch_cli.main(args + ["--force-reexport"]), 0)
            self.assertIs(run.call_args.kwargs["force_reexport"], True)

    def test_cli_reports_structured_sync_errors_without_a_traceback(self):
        from scene_batch import cli as scene_batch_cli

        with tempfile.TemporaryDirectory() as td:
            plan_path = Path(td) / "plan.json"
            plan_path.write_text(json.dumps({"items": []}), encoding="utf-8")
            state_path = Path(td) / "sync-state.json"
            args = [
                "sync", "--plan", str(plan_path), "--state", str(state_path), "--dry-run",
            ]

            stdout = io.StringIO()
            with mock.patch("scene_batch.cli.execute_sync", side_effect=LrOpsError("bridge exploded")), \
                    mock.patch("sys.stdout", new=stdout):
                code = scene_batch_cli.main(args)
            self.assertEqual(code, 2)
            payload = json.loads(stdout.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["error_type"], "LrOpsError")
            self.assertIn("bridge exploded", payload["error"])

            stdout = io.StringIO()
            partial = {"ok": False, "status": "partial", "failed_stems": ["P1"]}
            with mock.patch("scene_batch.cli.execute_sync", return_value=partial), \
                    mock.patch("sys.stdout", new=stdout):
                code = scene_batch_cli.main(args)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(stdout.getvalue()), partial)

    def test_segmentation_and_resegmentation_reject_duplicate_stems(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = root / "raw"
            raw.mkdir()
            _make_synthetic_jpeg(raw / "DUP.jpg", (150, 150, 150))
            shutil.copyfile(raw / "DUP.jpg", raw / "DUP.jpeg")
            with self.assertRaisesRegex(ValueError, "duplicate stems"):
                run_segmentation(raw, root / "seg", min_segment=1, workers=1)

            scenes_json = root / "scenes.json"
            scenes_json.write_text(json.dumps({
                "input_dir": str(raw),
                "photos": [
                    {"stem": "DUP", "timestamp": 1.0, "neutral_a": 0.0, "neutral_b": 0.0,
                     "neutral_l": 50.0, "median_l": 50.0, "sharpness": 1.0},
                    {"stem": "DUP", "timestamp": 2.0, "neutral_a": 1.0, "neutral_b": 1.0,
                     "neutral_l": 50.0, "median_l": 50.0, "sharpness": 1.0},
                ],
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Duplicate photo stems"):
                resegment_from_json(scenes_json, root / "reseg", min_segment=1)

    def test_sync_plan_rejects_duplicate_scene_and_catalog_stems(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "DUP.jpg")
            state.add_vc("vc-1", "m-1")
            duplicate_scenes = {
                "photos": [
                    {"stem": "DUP", "scene_id": "S01"},
                    {"stem": "dup", "scene_id": "S02"},
                ],
                "scenes": [],
            }
            with self.assertRaisesRegex(ValueError, "duplicate photo stems"):
                build_sync_plan(
                    duplicate_scenes, {"scenes": {}}, list(state.photos.values()),
                    flag_filter="all",
                )

            state.add_master("m-2", "dup.jpg")
            unique_scenes = {"photos": [{"stem": "DUP", "scene_id": "S01"}], "scenes": []}
            recipes = {"scenes": {"S01": {"settings": {"Exposure2012": 0.1}}}}
            with self.assertRaisesRegex(ValueError, "multiple master photos"):
                build_sync_plan(
                    unique_scenes, recipes, list(state.photos.values()), flag_filter="all",
                )

    def test_protected_targets_are_reported_as_partial_not_completed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = _MockBridgeState(root)
            state.add_master("m-1", "P1.jpg")
            state.add_vc("vc-1", "m-1", copy_name="TRLR Scene")
            plan = _simple_sync_plan(state, {"P1": "vc-1"})
            # The copy becomes protected after planning; the apply phase must
            # skip it and the final result must not claim a completed sync.
            state.photos["vc-1"]["edit_protected"] = True

            server, client = _start_mock_bridge(state, root / "missing-config.json")
            try:
                export_dir = root / "exports"
                result = execute_sync(client, plan, root / "sync-state.json", output_dir=export_dir)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["skipped_protected"], ["P1"])
                self.assertEqual(result["applied_count"], 0)
                self.assertEqual(result["exported_count"], 0)
                self.assertEqual(state.batch_posts, [])
                self.assertFalse((export_dir / "P1.jpg").exists())
                saved = json.loads((root / "sync-state.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["items"]["P1"]["status"], "skipped_protected")
            finally:
                server.shutdown()
                server.server_close()

    def test_execute_sync_rejects_duplicate_plan_stems_before_export(self):
        with tempfile.TemporaryDirectory() as td:
            plan = {"items": [
                {"stem": "DUP", "vc_uuid": "vc-1", "recipe_hash": "a", "settings": {}},
                {"stem": "dup", "vc_uuid": "vc-2", "recipe_hash": "b", "settings": {}},
            ]}
            with self.assertRaisesRegex(ValueError, "duplicate stems"):
                execute_sync(None, plan, Path(td) / "state.json", dry_run=True)


if __name__ == "__main__":
    unittest.main()
