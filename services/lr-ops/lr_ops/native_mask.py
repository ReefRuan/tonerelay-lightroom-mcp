"""Validation for native SDK masks on isolated virtual copies."""
import math
import re

COMMAND = "native_mask"
TOKEN = re.compile(r"^native-mask-md5-v1:[0-9a-f]{32}$")
LOCAL_FIELDS = frozenset("LocalExposure2012 LocalContrast2012 LocalHighlights2012 LocalShadows2012 LocalWhites2012 LocalBlacks2012 LocalClarity2012 LocalDehaze LocalTexture LocalSaturation LocalSharpness LocalLuminanceNoise LocalMoire LocalDefringe LocalTemperature LocalTint".split())


NORMALIZED_TONES = frozenset({"LocalHighlights2012", "LocalShadows2012"})


def writes(params):
    return params.get("action", "inspect") != "inspect"


def validate_request(params):
    allowed = {"shapes", "photo_uuid", "action", "mask_type", "correction_id", "settings", "name", "expected_token", "request_id", "expected_access_mode", "expected_catalog_identity"}
    if not isinstance(params, dict) or set(params) - allowed:
        raise ValueError("Unknown native-mask arguments")
    for key, limit in (("photo_uuid", 256), ("name", 256), ("correction_id", 256), ("request_id", 128)):
        if key in params and (not isinstance(params[key], str) or not 1 <= len(params[key]) <= limit):
            raise ValueError("Invalid " + key)
    if not params.get("photo_uuid"):
        raise ValueError("photo_uuid is required")
    action = params.get("action", "inspect")
    if not isinstance(action, str) or action not in {"inspect", "create", "update", "recompute"}:
        raise ValueError("native-mask action must be inspect, create, update or recompute")
    if writes(params):
        if not isinstance(params.get("expected_token"), str) or not TOKEN.fullmatch(params["expected_token"]) or not params.get("request_id"):
            raise ValueError("A fresh inspect token and unique request_id are required")
    if "shapes" in params:
        if action not in ("create", "update") or "mask_type" in params:
            raise ValueError("shapes requires create/update without AI mask_type")
        validate_shapes(params["shapes"], action == "create")
    if action == "create" and "correction_id" in params:
        raise ValueError("create does not accept correction_id")
    if action == "create" and "shapes" not in params and params.get("mask_type") not in ("subject", "sky", "background"):
        raise ValueError("Native AI mask_type must be subject, sky or background")
    if action == "update" and not params.get("correction_id"):
        raise ValueError("update requires correction_id")
    settings = params.get("settings", {})
    if not isinstance(settings, dict) or len(settings) > len(LOCAL_FIELDS):
        raise ValueError("Invalid local settings")
    if action in {"inspect", "recompute"} and (settings or "name" in params):
        raise ValueError("This action does not accept adjustments or a name")
    if action == "update" and not settings and "name" not in params and "shapes" not in params:
        raise ValueError("update requires settings or name")
    for key, value in settings.items():
        if key not in LOCAL_FIELDS or type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("Use supported finite numeric Local* settings in native storage units")
        if key in NORMALIZED_TONES and not -1 <= value <= 1:
            raise ValueError(f"{key} requires native units -1..1 (e.g. 0.18, not 18)")

# Coordinates refer to the uncropped native develop frame, not screen pixels.
def _number(v, lo, hi):
    return type(v) in (float, int) and lo <= v <= hi


def validate_shapes(shapes, create):
    if not isinstance(shapes, list) or not 1 <= len(shapes) <= 16:
        raise ValueError("shapes must contain 1..16 components")
    for index, shape in enumerate(shapes):
        if not isinstance(shape, dict):
            raise ValueError("Each shape must be an object")
        kind = shape.get("kind")
        op = shape.get("op", "add")
        if op not in ("add", "subtract", "intersect") or (create and not index and op != "add"):
            raise ValueError("Use add, subtract or intersect. A new group starts with add")
        keys = {"kind", "op"}
        if kind == "brush":
            keys.update(("path", "radius", "flow", "feather"))
            path = shape.get("path")
            if (not isinstance(path, list) or not 1 <= len(path) <= 128 or
                    any(not isinstance(p, list) or len(p) != 2 or
                        not all(_number(v, 0, 1) for v in p) for p in path)):
                raise ValueError("brush.path requires 1..128 normalized [x,y] points")
            if not _number(shape.get("radius"), .001, 1) or not _number(shape.get("flow"), 1, 100):
                raise ValueError("brush needs radius .001..1 and flow 1..100")
        elif kind in ("linear", "radial"):
            keys.add("bounds")
            b = shape.get("bounds")
            if not isinstance(b, list) or len(b) != 4 or not all(_number(v, -4, 5) for v in b):
                raise ValueError("bounds must contain four numbers in -4..5")
            if kind == "radial":
                keys.update(("angle", "feather", "inside"))
                if not (b[0] < b[2] and b[1] < b[3] and _number(shape.get("angle", 0), -360, 360)
                        and type(shape.get("inside", True)) is bool):
                    raise ValueError("radial requires ordered bounds, optional angle and inside")
            elif b[:2] == b[2:]:
                raise ValueError("linear gradient endpoints must differ")
        else:
            raise ValueError("shape.kind must be brush, linear or radial")
        if "feather" in keys and not _number(shape.get("feather"), 0, 100):
            raise ValueError("feather must be 0..100")
        if set(shape) - keys:
            raise ValueError("Unexpected fields for " + kind)
