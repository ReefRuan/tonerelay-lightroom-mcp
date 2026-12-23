"""MCP stdio adapter for ToneRelay for Lightroom.

``TOOLS`` is the executable tool reference; no hand-written tool count or list
is maintained in this module docstring. MCP initialization instructions are
compiled from ``prompts/manifest.json`` so the editing-agent prompt is a tested
project artifact rather than a second embedded documentation copy.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import sys
from pathlib import Path

from workbench_mcp import __version__
from workbench_mcp.refresh import inspect_generation
from workbench_mcp.prompt_loader import runtime_bundle
from workbench_mcp.workflow import OPERATIONS, describe_packages, parameter_table
from workbench_mcp.local_media import add_local_image_references

# Reuse the protocol-neutral Runtime package in this repository.
_WORKBENCH_APP = Path(__file__).resolve().parents[2] / "workbench"
if str(_WORKBENCH_APP) not in sys.path:
    sys.path.insert(0, str(_WORKBENCH_APP))
_LROPS_SERVICE = Path(__file__).resolve().parents[3] / "services" / "lr-ops"
if str(_LROPS_SERVICE) not in sys.path:
    sys.path.insert(0, str(_LROPS_SERVICE))

from lr_ops.native_mask import LOCAL_FIELDS, NORMALIZED_TONES  # noqa: E402
from workbench.runtime import Workbench, build_workbench  # noqa: E402
from workbench.folders import FolderError  # noqa: E402
from workbench.artifacts import (  # noqa: E402
    build_artifact_ref_from_bytes,
)
from workbench.lrops import JobPending, LrOpsError  # noqa: E402
from .project_help import BROWSE_GUIDANCE, PROJECT_LINE, first_result_note, help_content
from .rpc import invalid_request, rpc_error, valid_initialize
from workbench.state import StoreError  # noqa: E402
from workbench.targets import TargetError  # noqa: E402
from workbench.configuration_help import CONFIG_TOPICS  # noqa: E402

from workbench_mcp.media_tools import EXPORT_FORMATS, MediaTools, detected_editors  # noqa: E402
from workbench_mcp.settings_tools import TOOLS as SETTINGS_TOOLS  # noqa: E402

DEFAULT_LOCAL_PREVIEW_EDGE = 1024
PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "tonerelay-lightroom-mcp", "version": __version__}

RUNTIME_OPERATOR_INSTRUCTIONS, RUNTIME_GUIDES, WORKFLOWS = runtime_bundle(include_packages=True)
if set(WORKFLOWS) != set(OPERATIONS):
    raise ValueError("Inconsistent workflow index")

PRESET_SELECTOR_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "preset_name": {"type": "string", "minLength": 1},
        "preset_uuid": {"type": "string", "minLength": 1},
        "preset_folder": {"type": "string", "minLength": 1},
        "preset_scope": {"type": "string", "enum": ["lightroom", "plugin"]},
    },
    "anyOf": [{"required": ["preset_name"]}, {"required": ["preset_uuid"]}],
}

CANONICAL_UUID_PATTERN = (
    "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    "[0-9a-f]{4}-[0-9a-f]{12}$"
)

MARKS_PATCH_SCHEMA = {
    "type": "object", "additionalProperties": False, "minProperties": 1,
    "properties": {
        "rating": {"type": "integer", "minimum": 0, "maximum": 5},
        "flag": {"type": "string", "enum": ["pick", "unflagged", "reject"]},
        "color_label": {"type": "string", "enum": ["none", "red", "yellow", "green", "blue", "purple"]},
    },
}

SIDECAR_PROPERTIES = {
    "photo_uuid": {"type": "string", "minLength": 1, "maxLength": 256},
    "action": {"type": "string", "default": "inspect"},
    "confirm_xmp_mode": {"type": "boolean", "default": False},
    "expected_token": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
    "settings": {"type": "object", "additionalProperties": {"type": ["number", "boolean", "string"]}},
}

TOOLS = [
    {"name": "trlr_help",
     "description": "Read ToneRelay quick start, the Portal homepage, public author contact and the optional GitHub Star link. "
                    "Use for explicit product help, how-to-get-started, Portal or contact requests. Does not call Lightroom. Prefer packages for one or more workflows in one call, reuse schemas and examples. guide loads one detailed topic, query searches tool names, describe returns schemas. focus selects session tools for clients supporting list_changed, [] restores all.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "packages": {"type": "array", "items": {"type": "string", "enum": list(OPERATIONS)},
                      "minItems": 1, "maxItems": len(OPERATIONS), "uniqueItems": True},
         "guide": {"type": "string", "enum": list(RUNTIME_GUIDES)},
         "query": {"type": "string", "maxLength": 80},
         "describe": {"type": "array", "maxItems": 8, "items": {"type": "string"}},
         "focus": {"type": "array", "items": {"type": "string"}, "uniqueItems": True}}}},
    {
        "name": "trlr_refresh_mcp",
        "description": "Refresh this MCP connection's Runtime worker from the active installed generation, or inspect loaded versus active source fingerprints. Uses a stable stdio supervisor, verifies the candidate before replacement and preserves the previous worker on failure. Serial requests finish before refresh; it never stops the shared Bridge/Lightroom, replays jobs, changes credentials or installs/downloads software. Returns actual version, loaded source and current Runtime instructions, then requests tool rediscovery with tools/list_changed. Client cache refresh is not guaranteed; a client ignoring notifications still needs official reconnect. Only perform refresh when requested by the user. No Catalog authorization is needed for this MCP lifecycle operation. Direct unsupervised adapters return reconnect_required.",
        "inputSchema": {"type": "object", "additionalProperties": False,
                        "properties": {"action": {"type": "string", "enum": ["inspect", "refresh"], "default": "refresh"}}},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "trlr_native_mask",
        "description": "PREFERRED mask path. inspect for token. Writes require editable virtual copy, fresh expected_token and unique request_id. create with AI mask_type subject/sky/background OR experimental shapes. update by correction_id adjusts Local* and appends shapes. recompute for pending AI. Native storage units. Verify fresh preview, never replay unknown writes. No XMP.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["photo_uuid"],
                        "properties": {
                            "photo_uuid": {"type": "string", "minLength": 1, "maxLength": 256},
                            "view": {"type":"string", "enum":["mask","overlay","effect","compare","all"],
                                     "description":"Optional review. Inspect requires correction_id. Mask/overlay are approximate native-coordinate sketches, not LR alpha. Effect is current LR. Compare captures before/after create/update or uses off_uuid on inspect. All requests all available views."},
                            "off_uuid": {"type":"string","minLength":1,"maxLength":256,
                                         "description":"Existing same-master reference without the active correction, inspect compare/all only."},
                            "details": {"type": "boolean", "default": False,
                                        "description": "Include original before_settings/after_settings when available. May contain large brush arrays."},
                            "action": {"type": "string", "enum": ["inspect", "create", "update", "recompute"], "default": "inspect"},
                            "mask_type": {"type": "string", "enum": ["subject", "sky", "background"]},
                            "correction_id": {"type": "string", "minLength": 1, "maxLength": 256},
                            "name": {"type": "string", "minLength": 1, "maxLength": 256},
                            "settings": {"type": "object", "additionalProperties": False,
                                "properties": {k: ({"type": "number", "minimum": -1, "maximum": 1,
                                                   "description": "Native units, e.g. 0.18 for +18."}
                                                  if k in NORMALIZED_TONES else {"type": "number"})
                                               for k in sorted(LOCAL_FIELDS)}},
                            "shapes": {"type": "array", "minItems": 1, "maxItems": 16,
                                "description": "Uncropped native coordinates. First create op add. Brush requires path [x,y] pairs in 0..1, radius .001..1, flow 1..100, feather 0..100. Linear bounds [zeroX,zeroY,fullX,fullY]. Radial bounds [left,top,right,bottom], feather, optional angle and inside.",
                                "items": {"type": "object", "required": ["kind"], "additionalProperties": False,
                                    "properties": {
                                        "kind": {"enum": ["brush", "linear", "radial"], "type": "string"},
                                        "op": {"enum": ["add", "subtract", "intersect"], "type": "string"},
                                        "path": {"type":"array","minItems":1,"maxItems":128,"items":{"type":"array","minItems":2,"maxItems":2,"items":{"type":"number","minimum":0,"maximum":1}}},
                                        "bounds":{"type":"array","minItems":4,"maxItems":4,"items":{"type":"number","minimum":-4,"maximum":5}},
                                        "radius":{"type":"number","minimum":0.001,"maximum":1},
                                        "flow":{"type":"number","minimum":1,"maximum":100},
                                        "feather":{"type":"number","minimum":0,"maximum":100},
                                        "angle":{"type":"number","minimum":-360,"maximum":360},
                                        "inside":{"type":"boolean"}}}},
                            "expected_token": {"type": "string", "pattern": "^native-mask-md5-v1:[0-9a-f]{32}$"},
                            "request_id": {"type": "string", "minLength": 1, "maxLength": 128}}},
    },
    {
        "name": "trlr_update_xmp_sidecar",
        "description": "Inspect, patch or restore the XMP sidecar of an explicitly authorized proprietary RAW master. Separate from Episode editing: virtual copies share their master's file and are refused. inspect is read-only and returns a token covering XMP, ACR and current Catalog settings. update/restore require explicit user XMP-mode authorization, confirm_xmp_mode=true, a fresh expected_token and unique request_id; repeated request IDs recover the original Bridge job. Saves byte backups and Develop snapshot. Native metadata must be saved first to preserve current adjustments. File write is not Catalog application: returns reload-required and Agent Computer Use guidance. Do not replay unknown writes. restore uses a returned backup_id and still needs metadata reload.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["photo_uuid"],
                        "properties": {**SIDECAR_PROPERTIES,
                                       "action": {"type": "string", "enum": ["inspect", "update", "restore"], "default": "inspect"},
                                       "backup_id": {"type": "string", "pattern": CANONICAL_UUID_PATTERN}}},
    },
    {
        "name": "trlr_apply_mask",
        "description": "Master-only XMP mask path: create, edit, inspect or verify a mask through its XMP on an explicitly authorized RAW master. NOT the default mask route — for masks on a virtual copy use trlr_native_mask first; this tool refuses virtual copies and requires explicit XMP-mode authorization. inspect returns correction IDs, local settings and actual Catalog/XMP components. create accepts one explicit native MaskGroupBasedCorrections XML template, optional name and Local* settings; mask_type alone cannot synthesize semantic AI segmentation/ACR bytes and returns structured Computer Use fallback with the Masking button location. Creation of an XML descriptor is NOT proof of a working mask. update modifies one exact correction_id while preserving other masks and metadata. Writes address a RAW master, require explicit XMP-mode user authorization, confirm_xmp_mode=true, fresh expected_token and unique request_id, and preserve backup bytes. After native metadata reload, verify checks Catalog mask presence, component errors and requested Local* parameters; coverage stays unverified and the Agent must inspect a fresh preview. Runtime never invokes Computer Use automatically.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["photo_uuid"],
                        "properties": {**SIDECAR_PROPERTIES,
                                       "action": {"type": "string", "enum": ["inspect", "create", "update", "verify"], "default": "inspect"},
                                       "correction_id": {"type": "string", "minLength": 1},
                                       "name": {"type": "string", "maxLength": 4096},
                                       "mask_type": {"type": "string", "maxLength": 128},
                                       "mask_xml": {"type": "string", "maxLength": 8388608}}},
    },
    {
        "name": "trlr_get_photo_marks",
        "description": "Read ratings, pick/reject flags, colors and raw label text for 1–200 explicit photo UUIDs in the authorized Catalog. Returns per-photo snapshots and marks_token for protected writes. Treat every existing mark, including custom/white labels and previous Agent marks, as protected. No Develop, selection or Catalog content changes.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["photo_uuids"],
                        "properties": {"photo_uuids": {"type": "array", "minItems": 1, "maxItems": 200, "uniqueItems": True,
                                                     "items": {"type": "string", "minLength": 1, "maxLength": 256}}}},
    },
    {
        "name": "trlr_set_photo_marks",
        "description": "Batch-write ratings, flags or colors on explicitly named photos; never Develop. skip_marked_photos (default) skips any already-marked photo; fill_empty_fields preserves existing fields and fills only absent ones. Requires marks_token from the preceding read and a unique request_id. Returns operation_id, status, counts and only skipped/exceptional items; full evidence stays in Runtime. Reject never deletes. Repeated request_id deduplicates. User requests to mark an explicit scope authorize this write; inspection alone does not.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["items", "request_id"],
                        "properties": {
                            "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
                            "protection_mode": {"type": "string", "enum": ["skip_marked_photos", "fill_empty_fields"], "default": "skip_marked_photos"},
                            "items": {"type": "array", "minItems": 1, "maxItems": 200, "items": {
                                "type": "object", "additionalProperties": False,
                                "required": ["photo_uuid", "expected_marks_token", "patch"],
                                "properties": {"photo_uuid": {"type": "string", "minLength": 1, "maxLength": 256},
                                               "expected_marks_token": {"type": "string", "minLength": 1, "maxLength": 4096},
                                               "patch": MARKS_PATCH_SCHEMA}}}}},
    },
    {
        "name": "trlr_get_mark_operation",
        "description": "Read a stored mark operation without repeating writes. Default: compact status, counts and skipped/exceptional items. details=true returns full per-photo before/after/readback evidence for inspection. Completed records work offline; uncertain operations reconcile only their original Bridge job.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["operation_id"],
                        "properties": {"operation_id": {"type": "string", "pattern": CANONICAL_UUID_PATTERN},
                                       "recovery": {"type": "boolean", "description": "Prepare only confirmed unchanged failed items, no writes."},
                                       "details": {"type": "boolean", "default": False}}},
    },
    {
        "name": "trlr_undo_photo_marks",
        "description": "Undo one confirmed mark operation. Restores only fields it changed and preserves later user edits. Returns a new operation_id, compact counts and skipped/exceptional items. Full undo evidence stays in Runtime. No global Lightroom Undo or uncertain-write replay.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["operation_id", "request_id"],
                        "properties": {"operation_id": {"type": "string", "pattern": CANONICAL_UUID_PATTERN},
                                       "request_id": {"type": "string", "minLength": 1, "maxLength": 128}}},
    },
    {
        "name": "trlr_get_runtime_config",
        "description": "View current Runtime settings immediately, with configuration entry points and built-in tutorials. Call with no arguments for the redacted overview and help-topic index, or choose a topic for its step-by-step guide, effects and verification. Covers component versions, safe/full, Sandbox, Catalog, image sizes, folder access, connection, credentials, data root and execution flags. For topic=versions always show reply_footer_markdown verbatim below the version details, even on repeat queries. topic=versions reports this MCP server version and live Lightroom/plugin version/build; disconnected or missing live values are null. This read-only query works before Catalog binding, while authorization is blocked, and when Lightroom is disconnected; unavailable live values are marked unknown. catalog.binding_recorded reports whether the Target remembers an identity; active_identity_status reports the live observation. A null bound_catalog display name does not mean unbound, and a remembered binding does not mean authorized. catalog.access_mode.expected is the effective expected mode and does not prove it was saved; expected_source and expected_persisted report its source and persistence status. configuration reports the config.json revision and reload rules. It never returns credentials, bridge URLs, absolute host/Catalog paths or opaque Catalog identities, and cannot write settings.",
        "inputSchema": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "topic": {"type": "string", "enum": list(CONFIG_TOPICS),
                          "default": "overview",
                          "description": "overview returns current settings and tutorial entry points; a specific topic adds its complete configuration tutorial to the same current-state snapshot."},
            },
        },
    },
    {
        "name": "trlr_get_presentation_config",
        "description": "Read image presentation budgets from shared config.json. codex_preview_max_edge sets the default image budget. edit_render_max_edge controls in-place work renders and caps the render size of newly created Episodes. Both defaults are 1024. Neither setting changes Lightroom develop settings or final export output.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "trlr_set_presentation_config",
        "description": "Persist one or both image presentation budgets in pixels. Each is a positive integer and defaults to 1024. The Codex cap applies to later native-image responses. The edit-render setting applies to later in-place work renders and to newly created Episodes. Existing rendered artifacts are immutable. This tool does not change Lightroom develop settings or final exports.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "codex_preview_max_edge": {"type": "integer", "minimum": 1},
                "edit_render_max_edge": {"type": "integer", "minimum": 1},
            },
            "anyOf": [
                {"required": ["codex_preview_max_edge"]},
                {"required": ["edit_render_max_edge"]},
            ],
        },
    },
    {
        "name": "trlr_health",
        "description": "Check bridge reachability and the read-only live Catalog policy. "
                       "Returns the configured/active access mode, opaque Catalog identity, "
                       "safe-mode registration match, authorization status and a reason when "
                       "blocked. An unconfigured Target requires binding through "
                       "trlr_confirm_catalog under the Runtime Catalog rules before photo operations. This tool cannot change "
                       "or elevate the Lightroom access mode. The response also contains "
                       "a short first-use guidance for the assistant.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "trlr_list_catalogs",
        "description": "Discover accessible Lightroom .lrcat files on the local Runtime host and read Lightroom's live active Catalog through the plugin probe. This is read-only and reads only file names, sizes and modification times; it never opens Catalog databases. Results use home/volume-relative location hints, not absolute paths, and mark which local Catalogs can be switched to. For a remote Target, only the plugin-reported active Catalog is shown. Scanning uses a five-second cooperative budget and a directory limit; filesystem calls can still block. A partial scan reports scan_errors and scan_limit_reason, and does not prove other Catalogs are absent.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "trlr_confirm_catalog",
        "description": "Persist the active Runtime Target's binding to the currently open Catalog, with authorization determined by the Runtime Catalog rules. The supplied opaque identity must exactly match a fresh live plugin probe. It mirrors the plugin's current safe/full mode into the targets section of config.json without changing the plugin setting. To open another locally discovered Catalog, use trlr_switch_catalog instead. Safe mode still requires its existing Plugin Manager Sandbox registration.",
        "inputSchema": {
            "type": "object",
            "required": ["catalog_identity", "confirm_current_catalog"],
            "additionalProperties": False,
            "properties": {
                "expected_access_mode": {"type": "string", "enum": ["safe", "full"],
                    "description": "For automatic local binding pass the mode from health. Recheck eligibility and mode before saving."},
                "catalog_identity": {"type": "string", "minLength": 1,
                                     "description": "Current identity from trlr_health.catalog_policy.catalog_identity or the active entry in trlr_list_catalogs."},
                "confirm_current_catalog": {"type": "boolean", "const": True,
                                             "description": "True only when this binding is authorized under the Runtime Catalog rules; a current-photo task authorizes following a verified local active Catalog when can_follow_active=true."},
            },
        },
    },
    {
        "name": "trlr_switch_catalog",
        "description": "Ask the local OS file association to open a Catalog selected from trlr_list_catalogs, wait until Lightroom's live plugin probe reports that exact Catalog, then bind it to the active Runtime Target. This changes Lightroom's current Catalog and may interrupt the visible workflow; call only after warning the user and receiving explicit confirmation to switch and bind this exact Catalog. Requires confirm_switch_and_bind=true. Available only for a local Lightroom Target on macOS or Windows; remote Targets must be switched on their host. After the OS launch, Runtime retries observation for a 20-second window. Preparation, OS launch and an in-flight network request may add time; this is not a total call deadline. If the change is not observed, the existing Target binding is preserved.",
        "inputSchema": {
            "type": "object",
            "required": ["catalog_identity", "confirm_switch_and_bind"],
            "additionalProperties": False,
            "properties": {
                "catalog_identity": {"type": "string", "minLength": 1,
                                     "description": "Identity from trlr_list_catalogs for the exact desired Catalog."},
                "confirm_switch_and_bind": {"type": "boolean", "const": True,
                                             "description": "True only after the user confirms switching Lightroom to this Catalog and binding it."},
            },
        },
    },
    {
        "name": "trlr_list_issues",
        "description": "List recorded toolchain issues and manual reports, newest first. "
                       "Tool errors are recorded automatically when a tool raises. "
                       "An optional episode_id filters explicitly attached context.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "kind": {"type": "string",
                         "description": "Filter by recorded kind, e.g. tool_error or manual."},
                "episode_id": {"type": "string",
                               "description": "Filter to one Episode."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500,
                          "default": 50},
            },
        },
    },
    {
        "name": "trlr_report_issue",
        "description": "Manually record an issue or boundary observation into the "
                       "append-only issue log (e.g. 'bridge stopped polling after LR "
                       "restart'). Tool errors are recorded automatically; observations "
                       "and explicit manual reports remain in the append-only log.",
        "inputSchema": {
            "type": "object",
            "required": ["summary"],
            "additionalProperties": False,
            "properties": {
                "summary": {"type": "string", "minLength": 1, "maxLength": 500},
                "kind": {"type": "string", "default": "manual"},
                "episode_id": {"type": "string"},
                "detail": {"type": "object"},
            },
        },
    },
    {
        "name": "trlr_list_photos",
        "description": "List one filtered page of photos in the current authorized "
                       "Lightroom Catalog. name_contains is an ASCII case-insensitive file-name "
                       "substring; rating filters by star rating and rating=0 also "
                       "keeps unrated photos. Filtering, sorting and pagination run "
                       "inside Lightroom. Returns count (photos in this page), total "
                       "(filtered total), limit, offset, has_more and photos.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 2000,
                          "default": 100, "description": "Page size."},
                "offset": {"type": "integer", "minimum": 0, "default": 0,
                           "description": "Photos to skip after filtering."},
                "name_contains": {"type": "string", "maxLength": 256, "default": "",
                                  "description": "Literal file-name substring."},
                "rating": {"type": "integer", "minimum": 0, "maximum": 5,
                           "description": "Exact rating; 0 keeps unrated photos. "
                                          "Omit for no rating filter."},
            },
        },
    },
    {
        "name": "trlr_get_current_selection",
        "description": "Read the current Lightroom target photo and its leaf-folder summary. This is a live, read-only UI query: it does not change Lightroom selection, read an absolute path, create a Catalog record, or return an image. When no target photo is selected it returns target=null and folder=null.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "trlr_get_current_folder_previews",
        "description": "Show one page of the current target's leaf folder, with photo names and one native JPEG image block per available photo in item order. Uses read-only requestJpegThumbnail, with no export, virtual copy or import. Missing thumbnails are reported per photo. limit bounds image cost. Local image delivery may add a display reference before each image block; the agent uses it under the Runtime reply-body rules.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "size": {"type": "integer", "minimum": 64, "maximum": 2048,
                         "description": "Requested Lightroom thumbnail edge before the presentation cap."},
                "max_edge": {"type": "integer", "minimum": 64, "maximum": 2048,
                             "description": "Returned-image edge, further bounded by presentation config."},
            },
        },
    },
    {
        "name": "trlr_get_photo_preview",
        "description": "Get read-only requestJpegThumbnail images for one photo_uuid or 1..20 explicit photo_uuids, never both. Batch input preserves order and pins one Target/Catalog; missing thumbnails are reported per UUID, other failures stop the call. No virtual copy or selection change. Default thumbnail is unverified. pixel_crop renders a full JPEG locally. Map UUIDs to names from the photo inventory when presenting a batch. Use max_edge (not long_edge) to bound JPEG size. For culling use compact=true, display=false to reduce metadata without changing pixels.",
        "inputSchema": {
            "type": "object",
            "oneOf": [{"required": ["photo_uuid"]}, {"required": ["photo_uuids"]}],
            "additionalProperties": False,
            "properties": {
                "partial": {"type": "boolean", "default": False,
                            "description": "Batch only. Keep successes. Skip one SDK callback timeout. Stop on second timeout, pending job or bridge error. Check stopped/pending/not_started UUIDs."},
                "known_previews": {"type": "object", "maxProperties": 20,
                    "additionalProperties": {"type": "string", "pattern":"^[a-f0-9]{64}$"},
                    "description": "UUID to prior delivered JPEG sha256. Pass {} to request hashes. Omit unchanged image blocks."},
                "pixel_crop": {"type": "array", "minItems": 4, "maxItems": 4,
                    "items": {"type": "integer", "minimum": 0},
                    "description": "Single UUID only. [x,y,width,height] in full LR rendered JPEG pixels, top left. Renders full image locally, returns bounded crop only. Omit size and force."},
                "compact": {"type": "boolean", "default": False,
                            "description": "Only identity, fast-preview status, orientation and delivered JPEG metrics for ready items. Missing items keep their reasons."},
                "photo_uuid": {"type": "string", "minLength": 1},
                "photo_uuids": {"type": "array", "minItems": 1, "maxItems": 20, "uniqueItems": True,
                                "items": {"type": "string", "minLength": 1}},
                "size": {"type": "integer", "minimum": 64, "maximum": 2048},
                "force": {"type": "boolean", "default": False},
                "max_edge": {"type": "integer", "minimum": 64, "maximum": 2048},
            },
        },
    },
    {
        "name": "trlr_import_photos",
        "description": "Import explicit MCP Server-local image files or directories as master records into the authorized Catalog. Directories include immediate files by default; recursive=true includes descendants. Unsupported extensions and symlinks are skipped, with per-file UUID, byte count, SHA-256, EXIF capture_time (or unknown), actual path and errors. Files remain in place by default. move=true requires move_root and organizes verified copies into YYYY/YYYY-MM-DD/original-name (unknown-date when EXIF is absent), renaming collisions with -2 etc.; source deletion happens only after verified copy and successful import. Failures retain the source. The Bridge/Lightroom host must see the same persistent paths and bytes; no temporary-staging fallback. This is a Catalog write in safe and full modes. A unique request_id durably deduplicates the entire batch; changed input or Catalog/Target is rejected, uncertain writes are never replayed.",
        "inputSchema": {
            "type": "object", "additionalProperties": False,
            "required": ["paths", "request_id"],
            "properties": {
                "paths": {"type": "array", "minItems": 1,
                          "items": {"type": "string", "minLength": 1},
                          "description": "Explicit file or directory paths readable on the MCP Server host."},
                "recursive": {"type": "boolean", "default": False},
                "move": {"type": "boolean", "default": False},
                "move_root": {"type": ["string", "null"], "minLength": 1, "default": None},
                "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
            },
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "trlr_upload_photo",
        "description": "Read an image from the MCP Server's local filesystem, transfer "
                       "its bytes to the Lightroom host, and add a "
                       "master-photo record to the current authorized Catalog. Current "
                       "input staging is temporary, so this is not yet a durable long-term "
                       "asset-ingestion workflow. "
                       "This is a Catalog write in both safe and full modes; it does not "
                       "modify or move the source file on the MCP Server host.",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "additionalProperties": False,
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path readable on the MCP Server host; an Agent-side "
                                   "path is not uploaded automatically.",
                },
            },
        },
    },
    {
        "name": "trlr_list_develop_presets",
        "description": "List Lightroom develop preset metadata (public and this plugin's private presets). Read-only; settings are not returned and visual equivalence is not guaranteed.",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "default": ""},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 100},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
        }, "additionalProperties": False},
    },
    {
        "name": "trlr_get_develop_preset",
        "description": "Read one Lightroom develop preset's settings. Read-only; this does not prove visual equivalence.",
        "inputSchema": {**PRESET_SELECTOR_SCHEMA},
    },
    {
        "name": "trlr_compare_develop_presets",
        "description": "Compare two Lightroom develop presets by setting values. Read-only; ignored mask IDs do not establish visual equivalence.",
        "inputSchema": {"type": "object", "required": ["base", "candidate"], "properties": {
            "base": PRESET_SELECTOR_SCHEMA,
            "candidate": PRESET_SELECTOR_SCHEMA,
        }, "additionalProperties": False},
    },
]


# Episode tools share a persistent, versioned Runtime engine. The AI client
# owns decisions; the engine owns state, rendering, readback and artifacts.
def episode_tool(name, description, properties, required, **constraints):
    return {"name": "trlr_" + name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": required, "additionalProperties": False,
                            **constraints}}

SID = {"episode_id": {"type": "string"}}
LABEL = {"label": {"type": "string", "maxLength": 120,
                   "description": "Optional Episode label, at most 120 characters. Empty string clears it."}}
SNAPSHOTS = {"include_snapshots": {"type": "boolean", "default": False,
                                   "description": "Include full stored develop snapshots (source/baseline and per-version) and readback mismatch values. Default false uses hashed stand-ins for snapshots and bulky mismatch values. Retrieve full stored evidence with trlr_get_episode(include_snapshots=true); historical mismatch summaries cannot be expanded."}}
WRITE = {**SID, "base_revision": {"type": "integer"}, "request_id": {"type": "string", "description": "Fresh UUID per logical action. Reuse only to retry that same action."}}
TOOLS.extend([
    episode_tool("studio_photos", "List all photos in the current authorized Catalog and verify plugin capabilities. "
                 "The full scan is a long-running read that can take several minutes; for ordinary browsing, prefer "
                 "trlr_list_photos with a filter or trlr_list_folder_photos. "
                 "After an accepted full-inventory list_photos job times out, pass its original ID as resume_job_id "
                 "to read that job once without submitting or waiting for Lightroom. The configured Target, Catalog "
                 "and access mode must match. Pending responses retain the original job ID; terminal responses "
                 "report completed or failed. A resumed inventory is the original observation, without a fresh "
                 "capability probe. Probe, search and other job kinds cannot be resumed here. "
                 "Legacy jobs without the originating Target ID marker are not resumable.",
                 {"resume_job_id": {"type": "string", "pattern": CANONICAL_UUID_PATTERN}}, []),
    episode_tool("parameter_reference", "Read the Runtime parameter operation documentation: for each develop field, its contract (name, group, value structure, unit, allowed range, input condition) plus a checked explanation of what it means, how to fill it in and known limitations. Read-only; never calls Lightroom and contains no recommendation, recipe or aesthetic judgment. Use it to fill in trlr_edit_episode settings or trlr_render_parameter_variants values.",
                 {"identifiers": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 128},
                                   "minItems": 1, "maxItems": 64, "uniqueItems": True,
                                   "description": "Compact batch. Use alone. Unknown fields are listed separately."},
                  "identifier": {"type": "string", "description": "Exact develop field name, e.g. Exposure2012. Returns one entry."},
                  "query": {"type": "string", "description": "Optional AND keyword search over field name, title, unit and explanation. Ignored when identifier is given."}}, []),
    episode_tool("list_parameter_variant_results", "List factual Lightroom parameter-variant render records. Each record is tied to one source baseline and render environment. verification_status distinguishes XMP replay verification not_run, passed and failed; legacy verification_passed=false alone does not distinguish not run from failed. Rendering a variant does not automatically run replay verification. The Runtime does not rank, recommend, summarize or generalize these records.",
                 {"query": {"type": "string", "description": "Optional AND search over parameter and source identifiers."}}, []),
    episode_tool("create_episode", "Create an editing context from a master photo or one of its virtual copies; when the source is a virtual copy, its current develop state becomes the baseline (a virtual copy of the source is still created for rendering, so the source itself is never modified). The Episode creates its own independent virtual copies for the baseline and each edit version. The default same_capture_match mode requires reference_uuid and same_capture=true, explicitly established by the user; image dimensions do not establish alignment. mode=source_edit is the source-only execution mode: it accepts direct parameter edits and parameter-variant renders, but supplies no recipes or aesthetic choices.",
                 {"source_uuid": {"type": "string"}, "reference_uuid": {"type": "string"}, "same_capture": {"type": "boolean"}, "mode": {"type": "string", "enum": ["same_capture_match", "source_edit"], "default": "same_capture_match"}, "intent": {"type": "string"}, "long_edge": {"type": "integer", "minimum": 1, "default": 1024}, **LABEL, **SNAPSHOTS}, ["source_uuid"]),
    episode_tool("render_parameter_variants", "Asynchronously render 1 to 5 absolute values for one parameter on an Episode. Each copy inherits the current version's actual settings, and only the requested parameter is submitted. If the live base changes during the run, record the actual inherited snapshot and mark the drift. Poll trlr_get_episode for completion, then inspect images or call trlr_image_measure/trlr_image_compare on demand. This tool records render, readback and provenance facts only; it computes no image-response score and never recommends or selects a result. Curves use arrays as candidate values.",
                 {**WRITE, "parameter": {"type": "string"},
                  "values": {"type": "array", "minItems": 1, "maxItems": 5,
                              "items": {"oneOf": [{"type": "number"},
                                                    {"type": "array", "items": {"type": "integer"}}]}}},
                 [*WRITE, "parameter", "values"]),
    episode_tool("list_episodes", "List editing contexts, most recently touched first, with their label, bound photo, version summaries and a truncated last user message. Historical Episodes without a label return an empty string. Empty drafts are hidden unless include_empty=true. The summary has no message timestamp or pending marker: shortlist here, then call trlr_get_episode before deciding whether work is outstanding.", {"include_empty": {"type": "boolean", "default": False}}, []),
    episode_tool("get_episode", "Read label, revision, user requests, immutable versions, artifact references, readbacks and errors before editing. Historical Episodes without a label return an empty string. Image measurement and comparison are separate, explicit operations through trlr_image_measure and trlr_image_compare.", {**SID, **SNAPSHOTS}, ["episode_id"]),
    episode_tool("edit_episode", "Apply a develop patch to the current context, render it in Lightroom and record a new version. settings accepts any crs: develop field, not just a fixed list: numbers, booleans, numeric arrays (curves/mixers) and nested tables (masks/retouch). Known fields are range-checked; everything else is passed through and Lightroom decides the range. Read the returned version's readback_mismatches to see which keys Lightroom clamped or ignored -- that is the real boundary, reported instead of hidden.",
                 {**WRITE, "settings": {"type": "object"}, "note": {"type": "string"}, **SNAPSHOTS}, [*WRITE, "settings"]),
    episode_tool("stop_episode", "Request stopping after the current Lightroom render finishes. Completed immutable versions are retained without selecting a preferred result.", SID, list(SID)),
    episode_tool("restore_episode", "Select a saved immutable version in LR and make it current. Does not change the original master.",
                 {**WRITE, "version": {"type": "integer", "minimum": 0}, **SNAPSHOTS}, [*WRITE, "version"]),
    episode_tool("message_episode", "Persist user editing instructions, an assistant explanation, or an Episode label. Supply text, label, or both; label-only updates do not append a message. Saving metadata does not execute edits; use explicit execution tools and report only observed results.",
                 {**WRITE, **LABEL, "text": {"type": "string"}, "role": {"type": "string", "enum": ["user", "assistant"]}}, [*WRITE],
                 anyOf=[{"required": ["text"]}, {"required": ["label"]}]),
    episode_tool("verify_episode_xmp", "Serialize a version patch to XMP, parse its parameters, apply via LR SDK to a fresh inherited-baseline copy and compare real renders. Does NOT verify Lightroom's native preset-file importer or other photographs.",
                 {**WRITE, "version": {"type": "integer", "minimum": 0}, **SNAPSHOTS}, [*WRITE, "version"]),
    episode_tool("episode_artifact", "Read a published version image, reference, verified XMP or verification report. names: reference.jpg, v0.jpg, v1.xmp, verification1.json. Optional normalized crop [x,y,width,height] for image inspection only; does not edit LR geometry.",
                 {**SID, "name": {"type": "string"}, "max_edge": {"type": "integer", "minimum": 64}, "crop": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4}}, [*SID, "name"]),
])

TOOLS.extend([
    episode_tool("get_photo_settings", "Read the live full Develop settings of one explicit Catalog photo on a pinned, identity-bound connection. Two SDK snapshots report the latest observed settings and whether they changed during the read. A saved observation token permits field-level concurrency checks; changing observations are not labelled stable. Returns settings JSON and/or a serialized XMP representation with skipped fields reported. This is not an Episode version snapshot, rendered-image verification, color validation or native preset-import verification.",
                 {"photo_uuid": {"type": "string", "minLength": 1}, "format": {"type": "string", "enum": ["json", "xmp", "both"], "default": "both"}}, ["photo_uuid"]),
    episode_tool("episode_diff", "Compare two saved immutable Episode versions without Lightroom. Nonblocking even during a concurrent Episode write; reads one atomic persisted snapshot. observed_revision is the revision at read time and may differ from the latest revision after a concurrent write. Returns submitted-settings differences, full stored readback differences when available and each version's readback mismatches; no image score or preferred version.",
                 {**SID, "version_a": {"type": "integer", "minimum": 0}, "version_b": {"type": "integer", "minimum": 0}}, ["episode_id", "version_a", "version_b"]),
    episode_tool("replay_episode", "Replay one saved Episode version's submitted parameter state on a fresh virtual copy of the Episode baseline and publish a new immutable version. Requires current revision and unique request_id; preserves the source and all existing versions. Returns real settings readback and render evidence, including mismatches. This re-executes saved parameters; it does not restore arbitrary external edits or guarantee identical render bytes.",
                 {**WRITE, "version": {"type": "integer", "minimum": 0}, "note": {"type": "string"}, **SNAPSHOTS}, [*WRITE, "version"]),
])

# Shared read-only image comparison. Unlike measurement's broad source support,
# comparison only accepts hash-verified published Episode artifacts. It never refreshes a catalog thumbnail or
# renders/imports a folder source as a side effect.
EPISODE_IMAGE_SOURCE_SCHEMA = {
    "type": "object",
    "description": "One published episode render, addressed by episode_id and name.",
    "required": ["episode_id", "name"],
    "additionalProperties": False,
    "properties": {
        "episode_id": {"type": "string", "pattern": CANONICAL_UUID_PATTERN,
                       "description": "Canonical lowercase Episode UUID."},
        "name": {"type": "string", "pattern": "^(reference|v[0-9]+)\\.jpg$",
                 "description": "Published render: reference.jpg or vN.jpg."},
    },
}
IMAGE_COMPARE_SOURCE_SCHEMA = {
    "description": "A persisted server render; fast catalog and folder sources are excluded.",
    "oneOf": [
        EPISODE_IMAGE_SOURCE_SCHEMA,
    ],
}
IMAGE_VERSION_COMPARE_SOURCE_SCHEMA = {
    "description": "A hash-verified persisted Episode render. episode_version is a shortcut only for comparing two versions of the same Episode; it does not establish capture or alignment.",
    "oneOf": [
        EPISODE_IMAGE_SOURCE_SCHEMA,
        {
            "type": "object", "required": ["episode_version"],
            "additionalProperties": False,
            "properties": {
                "episode_version": {
                    "type": "object", "required": ["episode_id", "version"],
                    "additionalProperties": False,
                    "properties": {
                        "episode_id": {"type": "string", "pattern": CANONICAL_UUID_PATTERN},
                        "version": {"type": "integer", "minimum": 0},
                    },
                },
            },
        },
    ],
}
IMAGE_ROI_SCHEMA = {
    "type": "array", "minItems": 4, "maxItems": 4,
    "items": {"type": "number", "minimum": 0, "maximum": 1},
    "description": "Optional normalized [x,y,width,height], finite and inside 0..1.",
}
IMAGE_POINTS_SCHEMA = {
    "type": "array", "maxItems": 32,
    "items": {"type": "array", "minItems": 2, "maxItems": 2,
              "items": {"type": "number", "minimum": 0, "maximum": 1}},
    "description": "Optional normalized [x,y] sample points, at most 32; each finite and inside 0..1.",
}

COLOR_REFERENCE_SCHEMA = {
    "type": "object", "required": ["space", "values", "source_id"],
    "additionalProperties": False,
    "properties": {
        "space": {"type": "string", "enum": ["srgb8", "lab_d50", "lab_d65"]},
        "values": {"type": "array", "minItems": 3, "maxItems": 3,
                   "items": {"type": "number"}},
        "source_id": {"type": "string", "minLength": 1,
                      "description": "Caller-provided identifier for the source and edition of these reference values."},
    },
}

COLOR_PATCH_SCHEMA = {
    "type": "object", "required": ["id", "box"], "additionalProperties": False,
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "box": IMAGE_ROI_SCHEMA,
        "reference": COLOR_REFERENCE_SCHEMA,
    },
}

DIGITAL_PATCH_SCHEMA = {
    "type": "object", "required": ["id", "reference"],
    "additionalProperties": False,
    "properties": {"id": {"type": "string", "minLength": 1},
                   "reference": COLOR_REFERENCE_SCHEMA},
}

COLOR_REGION_SCHEMA = {
    "type": "object", "required": ["id", "box"],
    "additionalProperties": False,
    "properties": {"id": {"type": "string", "minLength": 1},
                   "box": IMAGE_ROI_SCHEMA},
}

TOOLS.extend([
    {
        "name": "trlr_capabilities",
        "description": "List the develop parameters, groups and known unsupported capabilities of the shared engine. Read-only metadata; does not call Lightroom.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "trlr_image_compare",
        "description": "Compare two persisted renders at their decoded native resolution. Each side is a hash-verified published Episode render; fast catalog thumbnails and folder files are excluded. The episode_version shortcut is only for two versions of the same Episode and resolves to the saved vN.jpg render; it does not establish alignment. distribution mode returns independent factual measurements and a right-minus-left scalar subset; histogram arrays remain per-image pixel counts, not a normalized distance. aligned mode additionally reports 0..255 encoded-sRGB 8-bit channel error and must only be used when the caller has asserted identical capture and alignment (the tool does not verify it). Returns metadata JSON plus a native JPEG preview image; it does not choose a side or make an aesthetic judgment. Unlike trlr_image_measure, comparison does not downscale before calculating metrics.",
        "inputSchema": {
            "type": "object",
            "required": ["left", "right"],
            "additionalProperties": False,
            "properties": {
                "left": IMAGE_VERSION_COMPARE_SOURCE_SCHEMA,
                "right": IMAGE_VERSION_COMPARE_SOURCE_SCHEMA,
                "mode": {"type": "string", "enum": ["distribution", "aligned"], "default": "distribution",
                         "description": "aligned = caller-asserted same capture/alignment; no automatic stretching."},
                "roi": IMAGE_ROI_SCHEMA,
                "max_edge": {"type": "integer", "minimum": 64, "maximum": 1024,
                             "description": "Longest edge of each side in the returned preview."},
            },
        },
    },
])


# Folder browsing uses an opaque root key plus a relative directory. With no
# explicit folder config, the root covers all paths available to Runtime.
FOLDER_ROOT_SCHEMA = {
    "type": "string",
    "pattern": "^[0-9a-f]{12}$",
    "description": "Root key from trlr_folder_roots. With default full access, this covers the Runtime host filesystem or one drive on a multi-volume host.",
}

FOLDER_REL_SCHEMA = {
    "type": "string",
    "default": "",
    "description": "Directory relative to the root, forward slashes, no '..'. "
                   "Empty means the root itself.",
}

TOOLS.extend([
    {
        "name": "trlr_folder_roots",
        "description": "List Runtime-host folder access roots as opaque keys with a "
                       "display label, plus which extensions are served directly and which need Lightroom. "
                       "config.json folders.mode=full covers filesystem paths allowed by the Runtime OS account; restricted narrows access to folders.roots. "
                       "No machine paths are returned. Read-only; does not call Lightroom.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "trlr_folder_scan",
        "description": "List image files in one directory under the current folder-access roots. Returns file keys, names, sizes and "
                       "which preview route each extension takes. Scanning never imports into the Lightroom "
                       "catalog and never modifies any file.",
        "inputSchema": {
            "type": "object",
            "required": ["root"],
            "additionalProperties": False,
            "properties": {
                "root": FOLDER_ROOT_SCHEMA,
                "dir": FOLDER_REL_SCHEMA,
            },
        },
    },
    {
        "name": "trlr_folder_preview",
        "description": "Preview one file from an allowed Runtime-host folder. Configured direct formats (JPEG/PNG/TIFF) are read straight from disk "
                       "(method=direct). RAW needs Lightroom; with catalog_write=allow its bytes are "
                       "transferred to the Lightroom host and a persistent master-photo record is added "
                       "to the current authorized Catalog. The original is not moved or "
                       "modified. safe and full have the same tool set; safe only adds the registered-"
                       "Sandbox restriction. Rendered previews are cached and reused. Returns metadata "
                       "JSON plus a native JPEG image.",
        "inputSchema": {
            "type": "object",
            "required": ["root", "name"],
            "additionalProperties": False,
            "properties": {
                "root": FOLDER_ROOT_SCHEMA,
                "name": {"type": "string", "minLength": 1,
                         "description": "File name within the directory, without any path."},
                "dir": FOLDER_REL_SCHEMA,
                "max_edge": {"type": "integer", "minimum": 64, "maximum": 2048,
                             "description": "Longest edge of the returned image, to bound token cost."},
                "render": {"type": "string", "enum": ["auto", "direct", "lightroom"],
                           "default": "auto",
                           "description": "auto routes by extension. 'direct' asks for the original bytes "
                                          "and is refused for RAW."},
                "catalog_write": {"type": "string", "enum": ["allow", "never"], "default": "never",
                                  "description": "'never' keeps this a pure read. Lightroom-rendered "
                                                 "previews always need 'allow' because rendering adds a "
                                                 "persistent master-photo record to the Catalog."},
            },
        },
    },
])


# ---- Independent image capabilities -------------------------------------------
# Business logic lives in workbench_mcp.media_tools. Measurement accepts one
# explicit source shape; branches are strict so mixed addressing cannot silently
# select the wrong image.

IMAGE_MEASURE_SOURCE_SCHEMA = {
    "description": "Exactly one image source. Mixed or extra addressing fields are rejected.",
    "oneOf": [
        {
            "type": "object", "required": ["photo_uuid"],
            "additionalProperties": False,
            "properties": {"photo_uuid": {"type": "string", "minLength": 1}},
        },
        {
            "type": "object", "required": ["root", "name"],
            "additionalProperties": False,
            "properties": {
                "root": FOLDER_ROOT_SCHEMA,
                "dir": FOLDER_REL_SCHEMA,
                "name": {"type": "string", "minLength": 1},
                "catalog_write": {"type": "string", "enum": ["allow", "never"],
                                  "default": "never"},
            },
        },
        {
            "type": "object", "required": ["episode_id", "name"],
            "additionalProperties": False,
            "properties": {
                "episode_id": {"type": "string", "pattern": CANONICAL_UUID_PATTERN},
                "name": {"type": "string", "pattern": "^(reference|v[0-9]+)\\.jpg$"},
            },
        },
    ],
}

TOOLS.extend([
    {
        "name": "trlr_export_image",
        "description": "JPEG export through Lightroom's render pipeline. Server-side render of a catalog photo "
                       "(photo_uuid). "
                       "Defaults to FULL resolution (no downscale). Use max_edge for a sized "
                       "deliverable or a smaller observation render. Oversized-source export failures automatically "
                       "retry at smaller edges and the response records the actual edge. "
                       "After an accepted export times out, pass its job ID as resume_job_id to "
                       "retrieve the original result for the same photo and bound Catalog without re-rendering. Returns "
                       "JSON metadata (artifact_ref + sha256 + export_path), optionally with a bounded view of "
                       "the same rendered JPEG when include_preview=true. export_path is on "
                       "the MCP Server host. TIFF/JPEG handoff preserves native full-size LR bytes. raw_xmp only prepares a local RAW path and separate settings, no rendering or editor control; "
                       "omit quality, format and max_edge for handoff. Never use for a preview alone.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["photo_uuid"],
            "properties": {
                "photo_uuid": {"type": "string", "minLength": 1},
                "reopen_id": {"type": "string", "pattern": "^handoff-[a-z0-9_]{8}$",
                              "description": "Reuse the verified file without rendering. Match catalog, photo_uuid and handoff. Pass export_path to the external editor separately or set open_in_photoshop=true."},
                "handoff": {"type": "string", "enum": ["tiff16", "jpeg100", "raw_xmp"],
                            "description": "tiff16/jpeg100 for rendered pixels. raw_xmp for original RAW path and separate versioned XMP path. Requires updated LR plugin."},
                "open_in_photoshop": {"type": "boolean", "default": False,
                                      "description": "With handoff and user permission, request Photoshop on macOS or Windows. Check editor_status and retain export_path."},
                "resume_job_id": {"type": "string", "pattern": CANONICAL_UUID_PATTERN},
                "include_preview": {"type": "boolean", "default": False},
                "max_edge": {"type": ["integer", "null"], "minimum": 64, "maximum": 16384,
                             "description": "Optional downscale cap in pixels. Omit (or null) for "
                                           "full resolution."},
                "format": {"type": "string", "enum": list(EXPORT_FORMATS), "default": "jpeg"},
                "quality": {"type": "integer", "minimum": 1, "maximum": 100, "default": 90,
                            "description": "JPEG only."},
            },
        },
    },
    {
        "name": "trlr_image_measure",
        "description": "Convert one image into a bounded numeric representation after downscaling to analysis_edge: RGB and relative-luminance distributions, saturation/hue, tonal-band statistics, clipping, optional point samples and optional 8x8 luma grid. Source is exactly one of catalog photo, an allowed folder file or published episode render. Large JPEGs use bounded decoder downsampling before analysis. If the source cannot be decoded within the pixel budget, use Lightroom to render a smaller JPEG and measure that image. Returns measurements and provenance only; the image stays server-side and no recommendation, comparison or aesthetic judgment is produced. Future semantic measurements can extend this representation without changing compare's native pairwise role.",
        "inputSchema": {
            "type": "object",
            "required": ["source"],
            "additionalProperties": False,
            "properties": {
                "source": IMAGE_MEASURE_SOURCE_SCHEMA,
                "roi": IMAGE_ROI_SCHEMA,
                "points": IMAGE_POINTS_SCHEMA,
                "sample_radius": {"type": "integer", "minimum": 0, "maximum": 32,
                                  "default": 2,
                                  "description": "Pixel radius around every requested point."},
                "grid": {"type": "boolean", "default": False,
                         "description": "Include an 8x8 per-cell luma grid."},
                "analysis_edge": {"type": "integer", "minimum": 64, "maximum": 4096,
                                  "default": 1024,
                                  "description": "Downscale cap before measuring."},
            },
        },
    },
    {
        "name": "trlr_color_patch_measure",
        "description": "Measure 1..32 caller-marked rectangles on one image at its available decoded resolution. Embedded ICC is converted to sRGB; absent ICC is assumed sRGB by the source adapter. Return median RGB8, hex and Lab D65 for each patch; with a caller-supplied sRGB8/Lab D50/Lab D65 reference, also return CIEDE2000. No chart detection or standard chart target is built in. A fast Catalog thumbnail remains unverified; use a published Episode render for strict comparison. Values are display-referred 8-bit facts, not RAW precision or proof of skin accuracy. Returns compact JSON only.",
        "inputSchema": {"type": "object", "required": ["source", "patches"],
                        "additionalProperties": False,
                        "properties": {
                            "source": IMAGE_MEASURE_SOURCE_SCHEMA,
                            "patches": {"type": "array", "minItems": 1,
                                        "maxItems": 32, "items": COLOR_PATCH_SCHEMA},
                        }},
    },
    {
        "name": "trlr_digital_color_references",
        "description": "Convert 1..32 caller-supplied sRGB8 or Lab D50/D65 patch references into a compact numeric sRGB8/hex display chart. Reports out-of-gamut clipping. Never supplies manufacturer reference data, discovers chart identity or certifies a physical chart. No image bytes or Lightroom call.",
        "inputSchema": {"type": "object", "required": ["patches"],
                        "additionalProperties": False,
                        "properties": {"patches": {"type": "array", "minItems": 1,
                                                  "maxItems": 32,
                                                  "items": DIGITAL_PATCH_SCHEMA}}},
    },
    {
        "name": "trlr_color_region_compare",
        "description": "Build a per-photo numeric color chart and compare it across two already-saved same-crop renders. Caller marks 1..12 rough regions once; the server deterministically selects low-texture tiles in the baseline, reuses exactly those coordinates in the candidate, and returns baseline/candidate RGB8, hex, Lab D65, Lab deltas and CIEDE2000 change plus alternative tile boxes for review. Optional marked baseline overlay helps confirm sampling positions. No skin/face detection, reference truth, aesthetic choice or Lightroom edit. Delta E here means rendered color change, not accuracy.",
        "inputSchema": {"type": "object",
                        "required": ["baseline", "candidate", "regions"],
                        "additionalProperties": False,
                        "properties": {
                            "baseline": IMAGE_COMPARE_SOURCE_SCHEMA,
                            "candidate": IMAGE_COMPARE_SOURCE_SCHEMA,
                            "regions": {"type": "array", "minItems": 1,
                                        "maxItems": 12, "items": COLOR_REGION_SCHEMA},
                            "include_overlay": {"type": "boolean", "default": False,
                                                "description": "Return one optional marked JPEG image block; default returns compact JSON only."},
                            "detail": {"type": "string", "enum": ["compact", "review"],
                                       "default": "compact",
                                       "description": "review includes alternate tiles and rough-box diagnostics."},
                        }},
    },
])


TOOLS.extend(SETTINGS_TOOLS)
TOOLS.append({
    "name": "trlr_review_images",
    "description": "Retrieve 1–9 saved renders in order for the reply body. Use operation_id for an in-place edit or episode_id plus name for a saved version. No live photo fallback, no edits. Grid labels A–I correspond to source order.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["sources"], "properties": {
        "sources": {"type": "array", "minItems": 1, "maxItems": 9, "items": {"oneOf": [
            {"type": "object", "additionalProperties": False, "required": ["operation_id"],
             "properties": {"operation_id": {"type": "string"}}},
            {"type": "object", "additionalProperties": False, "required": ["episode_id", "name"],
             "properties": {"episode_id": {"type": "string"}, "name": {"type": "string"}}},
        ]}},
        "layout": {"type": "string", "enum": ["grid", "individual"], "default": "grid"},
    }},
})
TOOLS.extend([
    {"name": "trlr_list_folders",
     "description": "Read the authorized Lightroom Catalog folder tree without a selected photo or UI changes. Opaque IDs are Catalog-scoped. Omit parent_id to list roots; parent_id lists descendants to depth (default one level); name_contains searches folder names, optionally beneath that parent. Counts include virtual copies and exclude videos; direct and subtree counts must not be added together. This is not a filesystem scan.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "parent_id": {"type": "string"}, "name_contains": {"type": "string", "maxLength": 256},
         "depth": {"type": "integer", "minimum": 1, "maximum": 16, "default": 1},
         "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
         "offset": {"type": "integer", "minimum": 0, "default": 0}}}},
    {"name": "trlr_list_folder_photos",
     "description": "Capture a fixed photo inventory for explicit Catalog folder_ids and optional descendants, rating and virtual-copy filters. rating=0 includes unrated photos even when they have flags/colors. Returns UUIDs, folder membership, mark summaries and next_cursor. Continue with only cursor and limit: membership/order stay fixed while ratings and UI selection change. Snapshot marks are not write tokens; read fresh trlr_get_photo_marks before writing. Snapshots expire after 24 hours and may be evicted under the bounded query-cache budget. Does not select, render or modify photos.",
     "inputSchema": {"type": "object", "additionalProperties": False,
         "oneOf": [{"required": ["folder_ids"]}, {"required": ["cursor"]}], "properties": {
             "folder_ids": {"type": "array", "minItems": 1, "maxItems": 200, "uniqueItems": True, "items": {"type": "string"}},
             "include_subfolders": {"type": "boolean"}, "rating": {"type": "integer", "minimum": 0, "maximum": 5},
             "include_virtual_copies": {"type": "boolean"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 100},
             "cursor": {"type": "string"}}}},
    {"name": "trlr_get_storage_usage",
     "description": "Read disk bytes/file counts under configured Runtime cache, previews, conversation media, saved exports, durable edit history and Bridge state roots. No Lightroom access or deletion. Bounded scan reports incomplete categories with bytes=null and observed_bytes as a lower bound. Does not include Lightroom's own previews or legacy caches outside configured roots.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "budget_seconds": {"type": "integer", "minimum": 1, "maximum": 30, "default": 5}}}}
])


# Display files are a client compatibility feature, not part of model vision.
# Keep this option outside edit payloads so changing delivery never replays writes.
IMAGE_RESPONSE_TOOLS = frozenset({
    "trlr_review_images", "trlr_apply_settings", "trlr_reset", "trlr_get_settings_operation",
    "trlr_get_photo_preview", "trlr_get_current_folder_previews",
    "trlr_episode_artifact", "trlr_folder_preview", "trlr_image_compare",
    "trlr_color_region_compare", "trlr_export_image", "trlr_native_mask",
})

FIRST_RESULT_TOOLS = frozenset({
    "trlr_get_photo_preview", "trlr_get_current_folder_previews",
    "trlr_apply_settings", "trlr_get_settings_operation",
    "trlr_episode_artifact", "trlr_export_image",
})
WORKING_COPY_ROUTING = {
    "trlr_create_episode": " For ordinary first-time editing, create only the v0 copy "
        "and continue on versions[0].photo_uuid with trlr_apply_settings. "
        "Do not immediately create another candidate with trlr_edit_episode.",
    "trlr_edit_episode": " Every call CREATES ANOTHER virtual copy. Use only for an "
        "explicit independent immutable candidate, not routine corrections or a style "
        "change on the existing working copy; use trlr_apply_settings for those.",
    "trlr_get_episode": " This is historical context for Episode operations, not a "
        "prerequisite for every in-place edit. Live work uses trlr_get_photo_settings.",
    "trlr_get_photo_settings": " Returns current photo metadata including copy_name "
        "and, with the matching plugin, master_uuid/edit_protected. settings_token "
        "identifies the observed Develop settings and Catalog; ordinary renames do not invalidate it.",
    "trlr_parameter_reference": " Also use these parameter contracts for "
        "trlr_apply_settings; a reference lookup does not require an Episode.",
    "trlr_native_mask": " Reuse the established working copy; do not clone to enter "
        "masking. Explicitly protected copies refuse writes, while inspect stays available.",
}
for _tool in TOOLS:
    _tool["description"] += WORKING_COPY_ROUTING.get(_tool["name"], "")
    if _tool["name"] in {"trlr_get_photo_preview", "trlr_review_images"}:
        _tool["inputSchema"]["properties"]["display_client"] = {
            "type": "string", "enum": ["auto", "codex", "workbuddy"], "default": "auto",
            "description": "Local reply-body Markdown format. Specify workbuddy if host identity is generic."}
    if _tool["name"] in IMAGE_RESPONSE_TOOLS:
        _tool["inputSchema"]["properties"]["preview_max_edge"] = {
            "type": "integer", "minimum": 1, "maximum": 2048,
            "description": ("Explicit one-call image budget replacing codex_preview_max_edge. No upscaling or export changes."
                + (" Local crop/ROI defaults to min(config,1024) when both edge arguments are omitted."
                   if _tool["name"] in {"trlr_get_photo_preview", "trlr_episode_artifact", "trlr_image_compare"} else "")),
        }
        _tool["inputSchema"]["properties"]["display"] = {
            "type": "boolean", "default": True,
            "description": "Add local references if allowed. False keeps native image blocks only.",
        }


# Keep a fixed MCP surface even when the host caches tools/list for the whole chat.
DIRECT = frozenset({"trlr_help", "trlr_health", "trlr_refresh_mcp"})
ENTRYPOINTS = DIRECT | {"trlr_read", "trlr_write"}
# New operations default to the write route until their side effects are reviewed.
READ_OPERATIONS = frozenset("trlr_" + name for name in """
get_photo_marks get_mark_operation get_runtime_config get_presentation_config
list_catalogs list_issues list_photos get_current_selection get_current_folder_previews
get_photo_preview list_develop_presets get_develop_preset compare_develop_presets
studio_photos parameter_reference list_parameter_variant_results list_episodes
get_episode episode_artifact review_images get_photo_settings episode_diff capabilities
image_compare folder_roots folder_scan folder_preview image_measure color_patch_measure
digital_color_references color_region_compare get_queue_status get_settings_operation
list_folders list_folder_photos get_storage_usage
""".split())


def route_for(name):
    if name in ENTRYPOINTS:
        return name
    return "trlr_read" if name in READ_OPERATIONS else "trlr_write"


def _operation_schema(_route):
    return {"type": "object", "additionalProperties": False,
            "required": ["tool", "arguments"], "properties": {
                "tool": {"type": "string", "enum": [t["name"] for t in TOOLS
                         if t["name"] not in ENTRYPOINTS and route_for(t["name"]) == _route]},
                "arguments": {"type": "object", "additionalProperties": True},
            }}


_ROUTING = " Use trlr_help(query=...) to search, describe=[name] for inputSchema. Pass original arguments unchanged."
TOOLS.extend([
    {"name": "trlr_read", "inputSchema": _operation_schema("trlr_read"),
     "description": "Read or inspect a ToneRelay operation. No catalog edits." + _ROUTING},
    {"name": "trlr_write", "inputSchema": _operation_schema("trlr_write"),
     "description": "Run an authorized edit, export, configuration or mixed operation. May change files or Lightroom." + _ROUTING},
])


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _compact_json(data):
    return {"content": [_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))]}


def _json_content(data) -> dict:
    return {"content": [_text(json.dumps(data, ensure_ascii=False, indent=2))]}


def _summarize_args(args: dict | None) -> dict:
    """Compact, JSON-safe view of tool arguments for the issue log: strings are
    truncated and anything non-primitive collapses to a type tag, so logging a
    failing call can never blow up the log or leak big payloads."""
    out = {}
    for key, value in (args or {}).items():
        if key in {"path", "folder_path", "absolute_path"}:
            out[key] = "<redacted>"
            continue
        if isinstance(value, str):
            out[key] = value[:120] + ("…" if len(value) > 120 else "")
        elif isinstance(value, (int, float, bool)) or value is None:
            out[key] = value
        elif isinstance(value, (list, tuple)):
            out[key] = f"<{type(value).__name__} len={len(value)}>"
        elif isinstance(value, dict):
            out[key] = f"<dict keys={sorted(value.keys())[:12]}>"
        else:
            out[key] = f"<{type(value).__name__}>"
    return out


def _image_content(path: Path, max_edge: int, extra: dict | None = None) -> dict:
    return _image_content_bytes(Path(path).read_bytes(), max_edge, extra)


def _jpeg_for_image_content(content: bytes, max_edge: int, *, quality: int = 85) -> tuple[bytes, tuple[int, int]]:
    """Encode one bounded JPEG image block and report its actual dimensions."""
    from PIL import Image
    with Image.open(io.BytesIO(content)) as source:
        # For an RGB JPEG, the encoded channel values remain in the source
        # colour space. Keep its ICC when resizing/re-encoding for Codex.
        icc_profile = source.info.get("icc_profile") if source.mode == "RGB" else None
        img = source.convert("RGB")
    if max(img.size) > max_edge:
        scale = max_edge / max(img.size)
        img = img.resize((max(1, round(img.width * scale)),
                          max(1, round(img.height * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    save_options = {"icc_profile": icc_profile} if icc_profile else {}
    img.save(buf, format="JPEG", quality=quality, **save_options)
    return buf.getvalue(), img.size


def _fast_preview_content(record: dict, max_edge: int, compact: bool) -> dict:
    if compact:
        fields = ("photo_uuid", "purpose", "cached", "freshness", "orientation")
        metadata = {key: record[key] for key in fields if key in record}
    else:
        metadata = {key: value for key, value in record.items() if key != "preview_path"}
    return _image_content_bytes(Path(record["preview_path"]).read_bytes(), max_edge,
                                metadata, include_byte_count=compact)


def _image_content_bytes(content: bytes, max_edge: int, extra: dict | None = None,
                         *, include_byte_count: bool = False) -> dict:
    jpeg, dimensions = _jpeg_for_image_content(content, max_edge)
    # Source/artifact dimensions describe immutable source bytes. Keep them
    # intact and identify the bounded JPEG actually delivered in this response.
    metadata = {**(extra or {}), 'delivered_image': {
        'mime_type': 'image/jpeg', 'dimensions': list(dimensions)}}
    if include_byte_count:
        metadata["delivered_image"]["bytes"] = len(jpeg)
    blocks = [_text(json.dumps(metadata, ensure_ascii=False))]
    blocks.append({
        "type": "image",
        "data": base64.b64encode(jpeg).decode("ascii"),
        "mimeType": "image/jpeg",
    })
    return {"content": blocks}


def _json_integer(value, name: str, minimum: int, maximum: int | None = None) -> int:
    """Normalize numbers JSON Schema considers integers; reject bool/non-finite values."""
    if type(value) is int:
        normalized = value
    elif type(value) is float and math.isfinite(value) and value.is_integer():
        normalized = int(value)
    else:
        raise ValueError(f"{name} must be an integer")
    if normalized < minimum or (maximum is not None and normalized > maximum):
        if maximum is None:
            raise ValueError(f"{name} must be an integer at least {minimum}")
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return normalized


class McpServer:
    def __init__(self, wb: Workbench):
        self.wb = wb
        self._media_tools = None
        self.focus = set()
        self.workbuddy = False

    @property
    def media_tools(self) -> MediaTools:
        """Independent export and measurement layer, loaded without import side effects."""
        if self._media_tools is None:
            self._media_tools = MediaTools(self.wb)
        return self._media_tools

    # ---- tool implementations -------------------------------------------------

    def call_tool(self, name: str, args: dict) -> dict:
        if not isinstance(args, dict):
            raise ValueError("tool arguments must be an object")
        # Unwrap before normal dispatch so rendering, receipts and errors run exactly once.
        if name in ("trlr_read", "trlr_write"):
            if set(args) != {"tool", "arguments"} or not isinstance(args["arguments"], dict):
                raise ValueError("Pass tool and an arguments object")
            return getattr(self, f"_tool_{name}")(**args)
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            raise StoreError(f"unknown tool {name}")
        try:
            params = dict(args or {})
            display = False
            client = "auto"
            if name in {"trlr_review_images", "trlr_get_photo_preview"}:
                client = params.pop("display_client", "auto")
                if client not in ("auto", "codex", "workbuddy"):
                    raise ValueError("Unknown display_client")
            if name in IMAGE_RESPONSE_TOOLS:
                display = params.pop("display", True)
                if type(display) is not bool:
                    raise ValueError("display must be boolean")
                for key in ("size", "max_edge"):
                    if key in params and params[key] is None and name != "trlr_export_image":
                        raise ValueError(f"{key} must be an integer")
                if "preview_max_edge" in params:
                    params["preview_max_edge"] = _json_integer(
                        params["preview_max_edge"], "preview_max_edge", 1, 2048)
            if name in IMAGE_RESPONSE_TOOLS and "long_edge" in params:
                raise ValueError("Use preview_max_edge for the returned image, max_edge for export size. Omit long_edge.")
            result = handler(**params)
            # A worker can serve many chats. Only the client knows what a user has seen.
            if (name in {"trlr_get_current_selection", "trlr_list_folders",
                         "trlr_list_folder_photos", "trlr_list_photos"}
                    and not params.get("cursor") and not params.get("offset")):
                result["content"].append(_text(BROWSE_GUIDANCE))
            has_image = any(block.get("type") == "image" for block in result.get("content", []))
            if display and has_image and os.environ.get("LR_XMP_MIMIC_CLIENT_LOCAL_IMAGES") != "0":
                result = add_local_image_references(
                    result, self.wb.store.root / "image-delivery",
                    inline_preview=(name == "trlr_review_images" or
                                    (name == "trlr_get_photo_preview" and "photo_uuids" not in params)
                                    or args.get("display") is True),
                    workbuddy=self.workbuddy if client == "auto" else client == "workbuddy")
            if (args.get("display") is True and name in FIRST_RESULT_TOOLS
                    and (has_image or name == "trlr_export_image")):
                note = first_result_note(self.wb.store.root)
                if note:
                    result["content"].append(_text(json.dumps(
                        {"first_result_note": note}, ensure_ascii=False)))
                    result.setdefault("structuredContent", {})["first_result_note"] = note
            return result
        except Exception as exc:
            # 工具炸了就自动落一条 issue——不靠 AI 或用户事后手写记录。
            # 记录本身再失败（比如磁盘满）不能掩盖原始错误。
            try:
                self.wb.issues.record(
                    "tool_error", f"{name}: {exc}", tool=name,
                    detail={"error_type": type(exc).__name__,
                            "args": _summarize_args(args)})
            except Exception:
                pass
            raise

    def _tool_trlr_list_issues(self, kind: str | None = None,
                               episode_id: str | None = None,
                               limit: int = 50) -> dict:
        return _json_content(self.wb.list_issues(kind=kind, episode_id=episode_id,
                                                 limit=limit))

    def _tool_trlr_report_issue(self, summary: str, kind: str = "manual",
                                episode_id: str | None = None,
                                detail: dict | None = None) -> dict:
        return _json_content(self.wb.report_issue(
            summary, kind=kind, episode_id=episode_id, detail=detail))

    def _tool_trlr_health(self) -> dict:
        health = self.wb.health()
        policy = health.get("catalog_policy") or {}
        if policy.get("can_follow_active"):
            health["current_catalog_action"] = {
                "when": "本机安装或当前图库任务直接执行，不要求回复绑定。仅查配置、健康或只读验收时不执行。不得迁移旧库任务。",
                "tool": "trlr_confirm_catalog",
                "arguments": {"catalog_identity": policy["catalog_identity"],
                              "expected_access_mode": policy["access_mode"],
                              "confirm_current_catalog": True},
            }
        result = _json_content({**health, "server_editors": detected_editors()})
        result["content"].append(_text(
            "首次为修图看图库时，按 server_editors 提示一次本机可选应用和模式（仅 LR、打开带图交给用户、授权按需代修）。已有选择不重复询问。"
            "首次回复按需显示官网链接。本对话已展示过则不要重复普通提示。"
            + BROWSE_GUIDANCE + "\n"
            "用户询问帮助、作者或 Star 时调用 trlr_help；"
            "首次成品的 Star 提示按工具回包和 Runtime 去重规则处理。"
        ))
        return result

    def _route(self, route, tool, arguments):
        if not isinstance(tool, str) or tool in ENTRYPOINTS:
            raise ValueError("Only underlying operations can be routed")
        spec = next((t for t in TOOLS if t["name"] == tool), None)
        if not spec:
            raise ValueError("Unknown operation. Use trlr_help(query='')")
        if route_for(tool) != route:
            raise ValueError(f"Use {route_for(tool)} for {tool}")
        schema = spec["inputSchema"]
        missing = set(schema.get("required", ())) - arguments.keys()
        extra = arguments.keys() - schema["properties"].keys() if schema.get("additionalProperties") is False else set()
        if missing or extra:
            raise ValueError(f"{tool}: missing={sorted(missing)}, unknown={sorted(extra)}. Use trlr_help(describe=['{tool}'])")
        return self.call_tool(tool, arguments)

    def _tool_trlr_read(self, tool, arguments):
        return self._route("trlr_read", tool, arguments)

    def _tool_trlr_write(self, tool, arguments):
        return self._route("trlr_write", tool, arguments)

    def _tool_trlr_help(self, query=None, describe=None, focus=None, guide=None, packages=None) -> dict:
        if packages is not None:
            if any(value is not None for value in (query, describe, focus, guide)):
                raise ValueError("Request packages separately from discovery and detailed guides")
            return _compact_json(describe_packages(packages, WORKFLOWS, TOOLS, route_for))
        if guide is not None:
            if not isinstance(guide, str) or guide not in RUNTIME_GUIDES:
                raise ValueError("Unknown guide. Use " + ", ".join(RUNTIME_GUIDES))
            if any(value is not None for value in (query, describe, focus)):
                raise ValueError("Request guide separately from tool discovery")
            return {"content": [_text(RUNTIME_GUIDES[guide])]}
        if query is not None or describe is not None or focus is not None:
            index = {tool["name"]: tool for tool in TOOLS}
            if query is not None and (not isinstance(query, str) or len(query) > 80):
                raise ValueError("query must be a string up to 80 characters")
            for names in (describe, focus):
                if names is not None and (not isinstance(names, list) or
                        any(not isinstance(n, str) or n not in index for n in names)
                        or len(set(names)) != len(names)):
                    raise ValueError("Use unique tool names from trlr_help(query='')")
            if describe is not None and len(describe) > 8:
                raise ValueError("describe accepts up to 8 tools")
            data = {}
            if query is not None:
                data["matches"] = [n for n in index if query.lower() in n.lower()]
            if describe is not None:
                data["schemas"] = [index[n] for n in describe]
            if query is not None or describe is not None:
                data["routes"] = {n: route_for(n) for n in [*data.get("matches", []), *(describe or [])]}
            if focus is not None:
                self.focus = set(focus) | {"trlr_help", "trlr_refresh_mcp"} if focus else set()
                data["focus"] = sorted(self.focus) or "all"
            return _json_content(data)
        return {"content": [_text(help_content())]}

    def _tool_trlr_get_runtime_config(self, topic: str = "overview") -> dict:
        snapshot = self.wb.runtime_config(topic=topic)
        snapshot["versions"]["mcp_server"] = __version__
        if topic == "versions":
            snapshot["reply_footer_markdown"] = PROJECT_LINE
        return _json_content(snapshot)

    def _tool_trlr_list_folders(self, **args):
        return _json_content(self.wb.catalog_folders.list(**args))

    def _tool_trlr_list_folder_photos(self, **args):
        return _json_content(self.wb.catalog_folders.photos(**args))

    def _tool_trlr_get_storage_usage(self, budget_seconds=5):
        from workbench.storage_usage import storage_usage
        return _json_content(storage_usage(self.wb.store.root, self.wb.presentation.config, budget_seconds))

    def _tool_trlr_refresh_mcp(self, action: str = "refresh") -> dict:
        if action not in ("inspect", "refresh"):
            raise ValueError("action must be inspect or refresh")
        manager = getattr(getattr(self.wb, "lrops", None), "bridge_manager", None)
        state = inspect_generation(SERVER_INFO, RUNTIME_OPERATOR_INSTRUCTIONS,
                                   manager.status if manager else None)
        if action == "refresh":
            state.update(status="reconnect_required", reason="Use the supervised python -m workbench_mcp entrypoint; this adapter cannot replace its own transport")
        return _json_content(state)

    def _tool_trlr_list_catalogs(self) -> dict:
        return _json_content(self.wb.catalog_inventory())

    def _tool_trlr_confirm_catalog(self, catalog_identity: str,
                                   confirm_current_catalog: bool = False,
                                   expected_access_mode=None) -> dict:
        return _json_content(self.wb.confirm_catalog(
            catalog_identity, confirm_current_catalog, expected_access_mode=expected_access_mode))

    def _tool_trlr_switch_catalog(self, catalog_identity: str,
                                  confirm_switch_and_bind: bool = False) -> dict:
        return _json_content(self.wb.switch_catalog(
            catalog_identity, confirm_switch_and_bind))

    def _tool_trlr_get_presentation_config(self) -> dict:
        return _json_content(self.wb.presentation.get())

    def _tool_trlr_set_presentation_config(self, codex_preview_max_edge=None,
                                           edit_render_max_edge=None) -> dict:
        return _json_content(self.wb.presentation.update(
            codex_preview_max_edge=codex_preview_max_edge,
            edit_render_max_edge=edit_render_max_edge))

    def _preview_budget(self, override):
        edge = override if override is not None else self.wb.presentation.get()["codex_preview_max_edge"]
        return min(edge, 2048)

    def _codex_preview_edge(self, value, override, maximum=2048, *, local=False) -> int:
        budget = self._preview_budget(override)
        if local and value is None and override is None:
            budget = min(DEFAULT_LOCAL_PREVIEW_EDGE, budget)
        if value is None:
            return min(budget, maximum) if maximum else budget
        return min(_json_integer(value, "max_edge", 64, maximum), budget)

    def _tool_trlr_list_photos(self, limit: int = 100, offset: int = 0,
                               name_contains: str | None = None,
                               rating: int | None = None) -> dict:
        return _json_content(self.wb.catalog_tools.search(
            limit=limit, offset=offset, name_contains=name_contains, rating=rating))

    def _tool_trlr_get_current_selection(self) -> dict:
        return _json_content(self.wb.current_selection())

    def _settings_response(self, record, include_preview=True, preview_max_edge=None):
        result = _json_content(record)
        if include_preview and record.get('preview'):
            content = self.wb.settings_operations.preview_bytes(record['operation_id'])
            result['content'].extend(_image_content_bytes(
                content, self._preview_budget(preview_max_edge),
                {'operation_id': record['operation_id'],
                 'artifact_ref': record['preview']})['content'])
        return result

    def _tool_trlr_apply_settings(self, photo_uuid, settings, expected_settings_token,
                                  request_id, render=True, preview_max_edge=None):
        return self._settings_response(self.wb.settings_operations.apply(
            photo_uuid, settings, expected_settings_token, request_id, render), preview_max_edge=preview_max_edge)

    def _tool_trlr_get_settings_operation(self, operation_id, details=False,
                                         include_preview=False, reconcile=False, preview_max_edge=None):
        if type(include_preview) is not bool:
            raise ValueError('include_preview must be boolean')
        if type(reconcile) is not bool:
            raise ValueError('reconcile must be boolean')
        if reconcile:
            self.wb.settings_operations.reconcile(operation_id)
        return self._settings_response(self.wb.settings_operations.get(
            operation_id, details), include_preview, preview_max_edge)

    def _tool_trlr_recover_connection(self):
        return _json_content(self.wb.recover_connection())

    def _tool_trlr_get_queue_status(self, job_id=None):
        return _json_content(self.wb.queue_status(job_id))

    def _tool_trlr_set_copy_protection(self, photo_uuid, protected):
        if type(protected) is not bool:
            raise ValueError('protected must be boolean')
        return _json_content(self.wb.run('set_copy_protection',
                            {'photo_uuid': photo_uuid, 'protected': protected}))

    def _tool_trlr_reset(self, operation_id, expected_settings_token, request_id, render=True, preview_max_edge=None):
        return self._settings_response(self.wb.settings_operations.reset(
            operation_id, expected_settings_token, request_id, render), preview_max_edge=preview_max_edge)

    def _tool_trlr_update_xmp_sidecar(self, **params) -> dict:
        return _json_content(self.wb.update_xmp_sidecar(**params))

    def _tool_trlr_apply_mask(self, **params) -> dict:
        return _json_content(self.wb.apply_mask(**params))

    def _tool_trlr_native_mask(self, details=False, view=None, off_uuid=None,
                               preview_max_edge=None, **params) -> dict:
        if type(details) is not bool:
            raise ValueError("details must be boolean")
        if view is None:
            if off_uuid is not None or preview_max_edge is not None:
                raise ValueError("Specify view to request a mask review")
            result = self.wb.native_mask(**params)
        else:
            from .mask_review import execute
            edge = min(2048, self._preview_budget(preview_max_edge))
            result, review, images = execute(self.wb, self.media_tools, params, view, off_uuid, edge)
            result = {**result, "review": review}
        if not details:
            result = {k:v for k,v in result.items() if k not in ("before_settings", "after_settings")}
        response = _json_content(result)
        if view is not None:
            for image in images:
                buf = io.BytesIO()
                image.save(buf, format="JPEG", quality=90)
                response["content"].append({"type":"image", "mimeType":"image/jpeg",
                                            "data":base64.b64encode(buf.getvalue()).decode("ascii")})
        return response

    def _tool_trlr_get_photo_marks(self, photo_uuids) -> dict:
        return {"content": [_text(json.dumps(self.wb.photo_marks.get(photo_uuids),
                                             ensure_ascii=False, separators=(",", ":")))]}

    def _tool_trlr_set_photo_marks(self, items, request_id,
                                  protection_mode="skip_marked_photos") -> dict:
        return _json_content(self.wb.photo_marks.set(items, request_id, protection_mode))

    def _tool_trlr_get_mark_operation(self, operation_id, details=False, recovery=False) -> dict:
        if type(recovery) is not bool:
            raise ValueError("recovery must be boolean")
        if recovery:
            return _json_content(self.wb.photo_marks.recovery(operation_id))
        return _json_content(self.wb.photo_marks.operation(operation_id, details=details))

    def _tool_trlr_undo_photo_marks(self, operation_id, request_id) -> dict:
        return _json_content(self.wb.photo_marks.undo(operation_id, request_id))

    def _tool_trlr_get_current_folder_previews(self, limit: int = 10, offset: int = 0,
                                                size=None, max_edge=None, preview_max_edge=None) -> dict:
        limit = _json_integer(limit, "limit", 1, 20)
        offset = _json_integer(offset, "offset", 0)
        max_edge = self._codex_preview_edge(max_edge, preview_max_edge)
        size = max(64, max_edge) if size is None else _json_integer(size, "size", 64, 2048)
        # Lightroom thumbnails have a 64px minimum independent of delivery.
        thumbnail_size = max(64, min(size, max_edge))
        gallery = self.wb.current_folder_gallery(
            limit=limit, offset=offset, size=thumbnail_size)
        page = gallery["page"]
        public_items = []
        display_items = []
        for index, item in enumerate(gallery["items"], start=page["offset"]):
            public = {"index": index, "photo": item["photo"]}
            if item["preview"]["state"] == "ready":
                record = item["record"]
                preview = {key: value for key, value in record.items()
                           if key != "preview_path"}
                public["preview"] = {"state": "ready", **preview}
                display_items.append((public, record))
            else:
                public["preview"] = dict(item["preview"])
                display_items.append((public, None))
            public_items.append(public)
        response = {
            "target": page["target"],
            "folder": page["folder"],
            "count": page["count"],
            "total": page["total"],
            "limit": page["limit"],
            "offset": page["offset"],
            "has_more": page["has_more"],
            "presentation": {
                "requested_thumbnail_size": size,
                "effective_thumbnail_size": thumbnail_size,
                "effective_max_edge": max_edge,
            },
            "items": public_items,
        }
        blocks = [_text(json.dumps(response, ensure_ascii=False))]
        # Full metadata is already in the page. Label each image by index/name
        # without duplicating UUIDs, provenance and preview records.
        for public, record in display_items:
            label = {"index": public["index"], "file_name": public["photo"]["file_name"]}
            if public["photo"].get("copy_name"):
                label["copy_name"] = public["photo"]["copy_name"]
            if record is None:
                label["state"] = "unavailable"
                blocks.append(_text(json.dumps(label, ensure_ascii=False)))
            else:
                blocks.extend(_image_content(Path(record["preview_path"]), max_edge, label)["content"])
        return {"content": blocks}

    def _tool_trlr_review_images(self, sources, layout="grid", preview_max_edge=None):
        import re
        from .local_media import comparison_grid
        if not isinstance(sources, list) or not 1 <= len(sources) <= 9 or layout not in ("grid", "individual"):
            raise ValueError("Use 1..9 saved sources and grid or individual")
        edge = self._preview_budget(preview_max_edge)
        frames = []
        for index, source in enumerate(sources):
            if not isinstance(source, dict) or not all(isinstance(v, str) and v for v in source.values()):
                raise ValueError("Each source requires a saved operation or episode image")
            try:
                if set(source) == {"operation_id"}:
                    raw = self.wb.settings_operations.preview_bytes(source["operation_id"])
                elif (set(source) == {"episode_id", "name"}
                      and re.fullmatch(r"(?:reference|v[0-9]+)\.jpg", source["name"])):
                    _, raw = self.wb.studio.artifact_payload(source["episode_id"], source["name"])
                else:
                    raise ValueError("Expected operation_id or episode_id with vN.jpg or reference.jpg")
            except (OSError, ValueError, StoreError) as exc:
                raise ValueError(f"Saved image {chr(65 + index)} unavailable: {exc}") from exc
            frames.append(raw)
        if layout == "individual" or len(frames) == 1:
            blocks = []
            for index, frame in enumerate(frames):
                blocks.extend(_image_content_bytes(frame, edge, {
                    "slot": chr(65+index), "source": sources[index]})["content"])
            return {"content": blocks}
        grid = comparison_grid(frames, edge)
        return _image_content_bytes(grid, edge, {
            "layout": "grid", "slots": {chr(65+i): source for i, source in enumerate(sources)}})

    def _tool_trlr_get_photo_preview(self, photo_uuid=None, size=None,
                                     force: bool = False, max_edge=None, photo_uuids=None,
                                     compact: bool = False, preview_max_edge=None, pixel_crop=None,
                                     partial=False, known_previews=None) -> dict:
        if type(partial) is not bool or (partial and photo_uuids is None):
            raise ValueError("partial requires batch photo_uuids")
        if known_previews is not None:
            import re
            if (pixel_crop is not None or not isinstance(known_previews, dict) or len(known_previews) > 20
                    or any(not isinstance(v,str) or not re.fullmatch("[0-9a-f]{64}", v) for v in known_previews.values())):
                raise ValueError("known_previews needs up to 20 UUID to sha256 entries, without pixel_crop")
        def deliver(record):
            result = _fast_preview_content(record, max_edge, compact)
            if known_previews is not None:
                blocks = result["content"]
                meta = json.loads(blocks[0]["text"])
                digest = hashlib.sha256(base64.b64decode(blocks[1]["data"])).hexdigest()
                meta["preview_sha256"] = digest
                if known_previews.get(record["photo_uuid"]) == digest:
                    meta["image_omitted"] = "unchanged"
                    blocks.pop()
                blocks[0] = _text(json.dumps(meta, ensure_ascii=False))
            return result
        if type(compact) is not bool:
            raise ValueError("compact must be a boolean")
        max_edge = self._codex_preview_edge(max_edge, preview_max_edge, local=pixel_crop is not None)
        if pixel_crop is not None:
            if (not isinstance(photo_uuid, str) or not photo_uuid.strip() or photo_uuids is not None
                    or size is not None or force is not False):
                raise ValueError("pixel_crop requires one photo_uuid, omit size and force")
            crop, info = self.media_tools.pixel_crop(photo_uuid, pixel_crop)
            return _image_content_bytes(crop, max_edge, info, include_byte_count=True)
        if size is None:
            size = max(64, max_edge)
        if type(size) is not int or not 64 <= size <= 2048:
            raise ValueError("size must be 64..2048")
        if type(force) is not bool:
            raise ValueError("force must be a boolean")
        thumbnail_size = max(64, min(size, max_edge))
        if photo_uuids is not None:
            if photo_uuid is not None:
                raise ValueError("provide photo_uuid or photo_uuids, never both")
            items = self.wb.preview_photos(photo_uuids, size=thumbnail_size, force=force, **({"partial": True} if partial else {}))
            blocks = []
            for item in items:
                if item["state"] != "ready":
                    blocks.append(_text(json.dumps(item, ensure_ascii=False)))
                    continue
                blocks.extend(deliver(item["record"])["content"])
            return {"content": blocks}
        if not isinstance(photo_uuid, str) or not photo_uuid:
            raise ValueError("photo_uuid is required")
        record = self.wb.preview_photo(
            photo_uuid, size=thumbnail_size, force=force)
        return deliver(record)

    def _tool_trlr_get_photo_settings(self, photo_uuid, format="both"):
        return _json_content(self.wb.studio.photo_settings(photo_uuid, format=format))

    def _tool_trlr_episode_diff(self, episode_id, version_a, version_b):
        version_a = _json_integer(version_a, "version_a", 0)
        version_b = _json_integer(version_b, "version_b", 0)
        return _json_content(self.wb.studio.version_diff(episode_id, version_a, version_b))

    def _tool_trlr_replay_episode(self, episode_id, version, **args):
        version = _json_integer(version, "version", 0)
        args.setdefault("include_snapshots", False)
        return _json_content(self.wb.studio.action(episode_id, "replay", version=version, **args))

    def _tool_trlr_export_image(self, include_preview=False, preview_max_edge=None, **args) -> dict:
        if type(include_preview) is not bool:
            raise ValueError("include_preview must be boolean")
        if "handoff" in args:
            if args.get("max_edge") is not None or "quality" in args or "format" in args:
                raise ValueError("handoff requires full resolution; omit max_edge, quality and format")
            args.pop("max_edge", None)
            if args.get("handoff") == "raw_xmp":
                if include_preview or preview_max_edge is not None or set(args) != {"photo_uuid","handoff"}:
                    raise ValueError("raw_xmp accepts photo_uuid only, no render, resume or application flags")
                from .raw_handoff import prepare
                return _json_content(prepare(self.wb, args["photo_uuid"]))
            record = self.media_tools.external_export(**args)
        else:
            if "reopen_id" in args:
                raise ValueError("reopen_id requires handoff")
            if args.pop("open_in_photoshop", False) is not False:
                raise ValueError("open_in_photoshop requires handoff")
            record = self.media_tools.export_image(**args)
        if include_preview:
            edge = self._preview_budget(preview_max_edge)
            return _image_content(Path(record["export_path"]), edge, record)
        return _json_content(record)

    def _tool_trlr_image_measure(self, **args) -> dict:
        return _json_content(self.media_tools.image_measure(**args))

    def _tool_trlr_color_patch_measure(self, **args) -> dict:
        return _json_content(self.media_tools.color_patch_measure(**args))

    def _tool_trlr_digital_color_references(self, **args) -> dict:
        return _json_content(self.media_tools.digital_color_references(**args))

    def _tool_trlr_color_region_compare(self, preview_max_edge=None, **args) -> dict:
        detail = args.pop("detail", "compact")
        if detail not in ("compact", "review"):
            raise ValueError("detail must be compact or review")
        result = self.media_tools.color_region_compare(**args)
        overlay = result.pop("overlay_jpeg", None)
        if detail == "compact" and overlay is None:
            for region in result["regions"]:
                for key in ("rough_box", "alternatives", "selection_texture_mad",
                            "selection_clip_fraction"):
                    region.pop(key, None)
        if overlay is None:
            return _json_content(result)
        edge = self._codex_preview_edge(1024, preview_max_edge, 1024)
        jpeg, dimensions = _jpeg_for_image_content(overlay, edge, quality=85)
        result["overlay"] = {"mime_type": "image/jpeg", "dimensions": list(dimensions),
                             "legend": "yellow rough region, green selected tile, orange alternatives"}
        return {"content": [_text(json.dumps(result, ensure_ascii=False)),
                            {"type": "image", "data": base64.b64encode(jpeg).decode("ascii"),
                             "mimeType": "image/jpeg"}]}

    def _tool_trlr_image_compare(self, left, right, mode='distribution', roi=None,
                                 max_edge=None, preview_max_edge=None):
        max_edge = self._codex_preview_edge(max_edge, preview_max_edge, 1024, local=roi is not None)
        result = self.media_tools.image_compare(
            left=left, right=right, mode=mode, roi=roi, max_edge=max(64, max_edge))
        preview = result["preview"]
        # ``compare_images`` makes a side-by-side board, whose width can be
        # larger than the per-side preview edge.  Reapply the global Codex
        # budget to the single image block that actually enters the context.
        preview_jpeg, dimensions = _jpeg_for_image_content(
            base64.b64decode(preview["base64"]), max_edge, quality=90)
        # Bytes travel as a native image block; the JSON block keeps only
        # mime type and dimensions so nothing is duplicated.
        result["preview"] = {"mime_type": "image/jpeg",
                             "dimensions": list(dimensions)}
        return {"content": [
            _text(json.dumps(result, ensure_ascii=False, indent=2)),
            {"type": "image", "data": base64.b64encode(preview_jpeg).decode("ascii"),
             "mimeType": "image/jpeg"},
        ]}


    def _tool_trlr_upload_photo(self, path: str) -> dict:
        p = Path(path)
        if not p.is_file():
            raise StoreError(f"no such file: {path}")
        return _json_content(self.wb.upload_photo(p.name, p.read_bytes()))

    def _tool_trlr_import_photos(self, paths, request_id, recursive=False, move=False, move_root=None):
        return _json_content(self.wb.import_photos(
            paths, request_id, recursive=recursive, move=move, move_root=move_root))

    def _tool_trlr_list_develop_presets(self, query="", limit=100, offset=0):
        return _json_content(self.wb.preset_tools.list(query, limit, offset))

    def _tool_trlr_get_develop_preset(self, **selector):
        return _json_content(self.wb.preset_tools.get(selector))

    def _tool_trlr_compare_develop_presets(self, base, candidate):
        return _json_content(self.wb.preset_tools.compare(base, candidate))

    def _tool_trlr_studio_photos(self, resume_job_id=None):
        if resume_job_id is None:
            return _json_content(self.wb.studio.photos())
        return _json_content(self.wb.studio.photos(resume_job_id=resume_job_id))

    def _tool_trlr_parameter_reference(self, identifier: str = None, query: str = "", identifiers=None):
        if identifiers is not None:
            if identifier is not None or query:
                raise ValueError("Use identifiers alone")
            return _compact_json(parameter_table(identifiers))
        return _json_content(self.wb.studio.parameter_reference(query, identifier))

    def _tool_trlr_list_parameter_variant_results(self, query: str = ""):
        return _json_content(self.wb.studio.list_parameter_variant_results(query))

    def _tool_trlr_create_episode(self, **args):
        configured_edge = self.wb.presentation.get()["edit_render_max_edge"]
        requested_edge = _json_integer(args.get("long_edge", 1024), "long_edge", 1)
        args["long_edge"] = min(requested_edge, configured_edge)
        # MCP contract: snapshots are opt-in (schema default false), unlike
        # the Studio internal default that keeps full state for local callers.
        args.setdefault("include_snapshots", False)
        return _json_content(self.wb.studio.create(**args))

    def _tool_trlr_render_parameter_variants(self, episode_id, **args):
        return _json_content(self.wb.studio.start_parameter_variants(episode_id, **args))

    def _tool_trlr_list_episodes(self, include_empty: bool = False):
        """List editing contexts, most recently touched first.

        Empty drafts (no source photo bound yet) are skipped by default. Each
        row is only a shortlist summary; callers must read the full Episode
        before deciding whether any work is outstanding.
        """
        rows = self.wb.studio.list()
        if not include_empty:
            rows = [row for row in rows if row.get('source_uuid')]
        return _json_content(rows)

    def _tool_trlr_get_episode(self, episode_id, include_snapshots=False):
        return _json_content(self.wb.studio.get(episode_id, include_snapshots=include_snapshots))

    def _tool_trlr_edit_episode(self, episode_id, **args):
        args.setdefault("include_snapshots", False)
        return _json_content(self.wb.studio.action(episode_id, 'edit', **args))

    def _tool_trlr_stop_episode(self, episode_id):
        return _json_content(self.wb.studio.stop(episode_id))

    def _tool_trlr_restore_episode(self, episode_id, **args):
        args.setdefault("include_snapshots", False)
        return _json_content(self.wb.studio.action(episode_id, 'restore', **args))

    def _tool_trlr_message_episode(self, episode_id, **args):
        return _json_content(self.wb.studio.action(episode_id, 'message', **args))

    def _tool_trlr_verify_episode_xmp(self, episode_id, **args):
        args.setdefault("include_snapshots", False)
        return _json_content(self.wb.studio.action(episode_id, 'verify', **args))

    def _tool_trlr_episode_artifact(self, episode_id, name, max_edge=None, crop=None, preview_max_edge=None):
        path, content = self.wb.studio.artifact_payload(episode_id, name)
        if path.suffix in ('.xmp', '.json'):
            return {"content": [_text(content.decode('utf-8'))]}
        max_edge = self._codex_preview_edge(max_edge, preview_max_edge, maximum=None, local=crop is not None)
        if name == 'reference.jpg':
            artifact = build_artifact_ref_from_bytes(
                content, filename=name, artifact_id=f'episode:{episode_id}:reference',
                source={'kind': 'episode_reference', 'episode_id': episode_id},
                purpose='verified', method='LrExportSession', freshness='verified',
                evidence_status='verified_render', color_space='sRGB')
        elif name.startswith('v') and name.endswith('.jpg'):
            number = int(name[1:-4])
            record = self.wb.studio.raw(episode_id)['versions'][number]
            artifact = build_artifact_ref_from_bytes(
                content, filename=name, artifact_id=f'episode:{episode_id}:v{number}',
                source={'kind': 'episode_render', 'episode_id': episode_id,
                        'version': number, 'photo_uuid': record.get('photo_uuid')},
                purpose='verified', method='LrExportSession', freshness='verified',
                evidence_status='verified_render', color_space='sRGB')
        else:
            artifact = build_artifact_ref_from_bytes(
                content, filename=name, artifact_id=f'episode:{episode_id}:{name}',
                source={'kind': 'derived_image', 'episode_id': episode_id, 'name': name},
                purpose='analysis', method='ImageTools.compare', freshness='derived',
                evidence_status='derived', color_space='sRGB')
        if crop is None:
            return _image_content_bytes(content, max_edge, {'episode_id': episode_id,
                                                    'artifact': name,
                                                    'artifact_ref': artifact})
        import math
        from PIL import Image
        if not isinstance(crop, list) or len(crop) != 4 or any(type(v) not in (float, int) or not math.isfinite(v) for v in crop):
            raise ValueError('crop must be [x,y,width,height]')
        x, y, w, h = crop
        if min(x,y) < 0 or min(w,h) <= 0 or x+w > 1 or y+h > 1:
            raise ValueError('crop outside normalized image bounds')
        with Image.open(io.BytesIO(content)) as original:
            box = (round(x*original.width), round(y*original.height), round((x+w)*original.width), round((y+h)*original.height))
            if box[2] <= box[0] or box[3] <= box[1]:
                raise ValueError('crop is smaller than one pixel')
            image = original.convert('RGB').crop(box)
            image.thumbnail((max_edge,max_edge))
            buffer = io.BytesIO()
            image.save(buffer, format='JPEG', quality=90)
        return {'content': [_text(json.dumps({'artifact': name, 'crop': crop,
                                              'artifact_ref': artifact,
                                              'delivered_image': {
                                                  'mime_type': 'image/jpeg',
                                                  'dimensions': list(image.size)}}, ensure_ascii=False)),
                               {'type':'image','mimeType':'image/jpeg','data':base64.b64encode(buffer.getvalue()).decode()}]}

    # Shared read-only image tools; no Lightroom call on any of these paths.

    def _tool_trlr_capabilities(self):
        data = dict(self.wb.studio.capabilities())
        data["limits"]["long_edge_max"] = self.wb.presentation.get()["edit_render_max_edge"]
        # The folder capability triple (direct / lightroom / scan-only) lives
        # with the folder layer, not in either protocol adapter.
        data["folder"] = self.wb.folders.public_state()["capabilities"]
        return _json_content(data)

    # Local folder browsing delegates to the protocol-neutral FolderLibrary.

    def _tool_trlr_folder_roots(self):
        return _json_content(self.wb.folders.public_state())

    def _tool_trlr_folder_scan(self, root=None, dir="", path=None):
        if path is not None:
            raise ValueError("不接受绝对路径；请先用 trlr_folder_roots 取 root，再用 dir 定位。")
        return _json_content(self.wb.folders.scan(root=root, rel=dir or ""))

    def _tool_trlr_folder_preview(self, root, name, dir="", max_edge=None,
                                  render="auto", catalog_write="never", preview_max_edge=None):
        max_edge = self._codex_preview_edge(max_edge, preview_max_edge)
        if catalog_write not in ("allow", "never"):
            raise ValueError('catalog_write must be "allow" or "never"')
        if render not in ("auto", "direct", "lightroom"):
            raise ValueError("render must be auto, direct or lightroom")
        # FolderLibrary needs at least 64px for the temporary source render.
        render_edge = max(64, min(self.wb.presentation.get()["edit_render_max_edge"], max_edge))
        record = self.wb.folders.preview(
            root=root, rel=dir or "", name=name, client=self.wb.catalog_client(),
            edge=render_edge,
            render=render, catalog_write=(catalog_write == "allow"))
        served = self.wb.folders.preview_bytes(record["key"])
        if served is None:
            raise StoreError("预览字节不可用；请重新扫描该目录。")
        return _image_content_bytes(served[0], int(max_edge), record)

    # ---- JSON-RPC plumbing ------------------------------------------------------

    def handle(self, msg: dict) -> dict | None:
        if problem := invalid_request(msg):
            return problem
        has_id = "id" in msg
        if not has_id and msg["method"] != "tools/call":
            return None
        response = self._dispatch(msg)
        return response if has_id else None

    def _dispatch(self, msg: dict) -> dict:
        method, msg_id = msg["method"], msg.get("id")
        try:
            if method == "initialize":
                if not valid_initialize(msg.get("params")):
                    return rpc_error(-32602, "Invalid initialize params", msg_id)
                client = msg["params"]["clientInfo"]["name"].lower()
                self.workbuddy = "workbuddy" in client or "codebuddy" in client
                experimental = msg["params"]["capabilities"].get("experimental")
                full = isinstance(experimental, dict) and experimental.get("tonerelay.fullTools") is True
                self.focus = set() if full else set(ENTRYPOINTS)
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": SERVER_INFO,
                    "instructions": RUNTIME_OPERATOR_INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": [t for t in TOOLS if not self.focus or t["name"] in self.focus]}
            elif method == "tools/call":
                params = msg.get("params", {})
                try:
                    if not isinstance(params, dict):
                        raise ValueError("params must be an object")
                    arguments = params.get("arguments", {})
                    if arguments is None:
                        arguments = {}
                    if not isinstance(arguments, dict):
                        raise ValueError("tool arguments must be an object")
                    return {"jsonrpc": "2.0", "id": msg_id,
                            "result": {**self.call_tool(params.get("name", ""),
                                                        arguments),
                                       "isError": False}}
                except JobPending as exc:
                    return {"jsonrpc": "2.0", "id": msg_id, "result": {
                        "content": [_text(f"error: {exc}")], "isError": True,
                        "structuredContent": {"job_id": exc.job_id, "command": exc.command,
                                              "status": exc.status}}}
                except (StoreError, LrOpsError, FolderError, TargetError, KeyError, ValueError,
                        TypeError, OSError) as exc:
                    return {"jsonrpc": "2.0", "id": msg_id,
                            "result": {"content": [_text(f"error: {exc}")],
                                       "isError": True}}
            else:
                return {"jsonrpc": "2.0", "id": msg_id,
                        "error": {"code": -32601, "message": f"method not found: {method}"}}
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}
        except Exception as exc:  # last-resort guard: never kill the loop
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32603, "message": str(exc)}}

    def serve(self, stdin, stdout) -> None:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                stdout.write(json.dumps({
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }) + "\n")
                stdout.flush()
                continue
            previous = self.focus
            response = self.handle(msg)
            if response is not None:
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                if isinstance(msg, dict) and msg.get("method") == "tools/call" and previous != self.focus and os.getenv("TONERELAY_MCP_WORKER") != "1":
                    stdout.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}) + "\n")
                stdout.flush()


def main() -> None:
    # The stdio transport is UTF-8 by contract. A Windows host that spawns the
    # server without PYTHONUTF8 / PYTHONIOENCODING decodes piped stdio with the
    # ANSI code page and surrogateescape: non-ASCII arguments (a Chinese
    # episode intent, say) arrive as lone-surrogate mojibake that later crashes
    # JSON persistence with "surrogates not allowed", and non-ASCII replies go
    # out as GBK bytes that clients read as mojibake. Pin both directions
    # regardless of the host environment.
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    workbench = build_workbench(manage_bridge=True)
    # Tool discovery must not wait for Bridge ownership or Lightroom. Actual
    # HTTP calls still perform the normal preflight before submitting work.
    workbench.lrops.bridge_manager.start_background(
        workbench.lrops.base, workbench.lrops.target.token)
    McpServer(workbench).serve(sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
