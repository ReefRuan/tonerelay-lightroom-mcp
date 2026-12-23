"""Compact, stateless task references derived from the registered tool schemas."""

from workbench.studio import parameter_specs
from .settings_tools import UUID

OPERATIONS = {
    "core": "health get_current_selection get_runtime_config confirm_catalog",
    "browse": "get_current_selection list_folders list_folder_photos list_photos get_photo_preview review_images",
    "culling": "get_photo_marks set_photo_marks get_mark_operation undo_photo_marks",
    "develop": ("create_episode get_photo_settings apply_settings get_settings_operation "
                "episode_artifact review_images get_photo_preview parameter_reference"),
    "mask": "native_mask get_photo_settings get_photo_preview",
    "match": "create_episode episode_artifact image_compare image_measure color_region_compare",
    "export": "export_image import_photos",
    "maintenance": "health get_runtime_config get_queue_status recover_connection refresh_mcp",
}

COMMON = ("Exposure2012", "Contrast2012", "Highlights2012", "Shadows2012", "Whites2012",
          "Blacks2012", "Vibrance", "Saturation", "Temperature", "Tint",
          "IncrementalTemperature", "IncrementalTint")

EXAMPLES = {
    "core": ("get_runtime_config", {"topic": "versions"}),
    "browse": ("get_photo_preview", {"photo_uuid": "<target.uuid>", "display": True}),
    "culling": ("set_photo_marks", {"request_id": "<new-id>", "protection_mode": "fill_empty_fields",
        "items": [{"photo_uuid": "<uuid>", "expected_marks_token": "<marks.marks_token>", "patch": {"rating": 4, "flag": "pick"}}]}),
    "develop": ("apply_settings", {"photo_uuid": "<copy-uuid>", "settings": {"Exposure2012": 0.0},
        "expected_settings_token": "<settings_token>", "request_id": "<new-lowercase-uuid>", "display": False}),
    "mask": ("native_mask", {"photo_uuid": "<copy-uuid>", "action": "inspect"}),
    "match": ("create_episode", {"mode": "same_capture_match", "source_uuid": "<uuid>",
                                  "reference_uuid": "<reference-uuid>", "same_capture": True}),
    "export": ("export_image", {"photo_uuid": "<copy-uuid>", "handoff": "tiff16"}),
    "maintenance": ("get_queue_status", {"job_id": "<job-id>"}),
}


def names(values, limit, field):
    if (not isinstance(values, list) or not 1 <= len(values) <= limit
            or any(not isinstance(x, str) or not x.strip() or len(x) > 128 for x in values)
            or len(set(values)) != len(values)):
        raise ValueError(f"{field} expects 1..{limit} unique non-empty names")
    return values


def parameter_table(identifiers):
    requested = names(identifiers, 64, "identifiers")
    index = {r["id"]: r for r in parameter_specs.parameter_records()}
    keys = ("id", "title", "value_type", "bounds", "unit", "input_type", "summary")
    rows = [{k: index[field][k] for k in keys if k in index[field]}
            for field in requested if field in index]
    return {"count": len(rows), "items": rows, "unknown": [k for k in requested if k not in index],
            "scope": "Check actual snapshot and write support. Bounds are constraints. Use identifier for full details."}


def field_summary(spec):
    kind = spec.get("type", "oneOf")
    if spec.get("pattern") == UUID["pattern"]:
        return "string(lowercase UUID)"
    if "enum" in spec:
        return spec["enum"]
    if kind == "array":
        kind += "[" + spec.get("items", {}).get("type", "") + "]"
    low = spec.get("minimum", spec.get("minItems"))
    high = spec.get("maximum", spec.get("maxItems"))
    if low is not None or high is not None:
        kind += f"({low if low is not None else ''}..{high if high is not None else ''})"
    if "default" in spec:
        kind += "=" + str(spec["default"]).lower()
    return kind


def describe_packages(request, guides, tools, route_for):
    requested = names(request, len(OPERATIONS), "packages")
    if any(k not in OPERATIONS for k in requested):
        raise ValueError("Unknown workflow. Available: " + ", ".join(OPERATIONS))
    index = {t["name"]: t["inputSchema"] for t in tools}
    operations, examples = {}, {}
    result = {"packages": {k: guides[k] for k in requested}, "operations": operations,
              "examples": examples, "notation": "* required, = default. Examples show syntax only."}
    for key in requested:
        for op in OPERATIONS[key].split():
            name = "trlr_" + op
            if name in operations:
                continue
            schema = index[name]
            required = schema.get("required", ())
            operations[name] = {"route": route_for(name), "fields": {
                field + ("*" if field in required else ""): field_summary(prop)
                for field, prop in schema.get("properties", {}).items()}}
        op, args = EXAMPLES[key]
        examples[key] = {"tool": "trlr_" + op, "arguments": args}
    if "develop" in requested:
        result["parameters"] = parameter_table(list(COMMON))
    return result
