"""Zero-token Scheme A batch sync: anchor recipe extraction, planning, command_batch apply, and serial export."""
from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import time
import uuid
from pathlib import Path

from PIL import Image

from .crop_math import compute_lr_crop, exif_to_lr_orientation
from .lrops_client import (
    DENY_SETTINGS,
    MAX_BATCH_COMMANDS,
    BatchExecutionError,
    BatchUnknownError,
    JobFailed,
    JobTerminalError,
    LrOpsBridgeClient,
    LrOpsError,
    validate_wb_patch,
)

CROP_KEYS = frozenset({
    "CropAngle", "CropBottom", "CropLeft", "CropRight", "CropTop", "CropConstrainToWarp",
})

RESETTABLE_CURVE_KEYS = frozenset({
    "ToneCurvePV2012",
    "ToneCurvePV2012Red",
    "ToneCurvePV2012Green",
    "ToneCurvePV2012Blue",
})

NON_RECIPE_KEYS = frozenset({
    "ProcessVersion",
    "CameraProfile",
    "CameraProfileDigest",
    "ProfileName",
    "Look",
    "WhiteBalance",
    "MaskGroupBasedCorrections",
    "PaintBasedCorrections",
    "RetouchAreas",
    "CircularGradientBasedCorrections",
    "GradientBasedCorrections",
    "LensProfileName",
    "LensProfileFilename",
    "LensProfileDigest",
    "LensProfileSetup",
}) | DENY_SETTINGS


def _canonical_hash(obj: object) -> str:
    encoded = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _same_setting_value(a, b) -> bool:
    if isinstance(a, (int, float)) and not isinstance(a, bool) and isinstance(b, (int, float)) and not isinstance(b, bool):
        return abs(float(a) - float(b)) <= 1e-4
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same_setting_value(x, y) for x, y in zip(a, b))
    return a == b


def _is_recipe_value(val) -> bool:
    if isinstance(val, (bool, int, float)):
        return True
    if isinstance(val, list) and 2 <= len(val) <= 512 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in val):
        return True
    return False


def extract_recipe_diff(
    anchor_settings: dict,
    master_settings: dict | None = None,
    *,
    include_crop: bool = False,
    reset_curves: bool = True,
) -> dict:
    """Extract portable Develop settings from an anchor virtual copy relative to its master.

    When ``reset_curves`` is True (default), tone/RGB curve keys present on the anchor
    (including default linear ``[0, 0, 255, 255]``) are always emitted so syncing onto
    pre-existing working virtual copies deterministically clears any stale curves.
    """
    master = master_settings or {}
    recipe: dict = {}

    for key, val in anchor_settings.items():
        if key in NON_RECIPE_KEYS:
            continue
        if not include_crop and key in CROP_KEYS:
            continue
        if not _is_recipe_value(val):
            continue
        if not (reset_curves and key in RESETTABLE_CURVE_KEYS):
            if key in master and _same_setting_value(val, master[key]):
                continue
        recipe[key] = val

    # Ensure RAW or rendered WB axes are always emitted as an explicit pair when customized.
    if anchor_settings.get("WhiteBalance") == "Custom":
        temp = anchor_settings.get("Temperature")
        tint = anchor_settings.get("Tint")
        if isinstance(temp, (int, float)) and isinstance(tint, (int, float)):
            recipe["Temperature"] = temp
            recipe["Tint"] = tint
        else:
            inc_temp = anchor_settings.get("IncrementalTemperature")
            inc_tint = anchor_settings.get("IncrementalTint")
            if isinstance(inc_temp, (int, float)) and isinstance(inc_tint, (int, float)):
                recipe["IncrementalTemperature"] = inc_temp
                recipe["IncrementalTint"] = inc_tint

    if ("Temperature" in recipe) ^ ("Tint" in recipe):
        temp = anchor_settings.get("Temperature")
        tint = anchor_settings.get("Tint")
        if isinstance(temp, (int, float)) and isinstance(tint, (int, float)):
            recipe["Temperature"] = temp
            recipe["Tint"] = tint

    if ("IncrementalTemperature" in recipe) ^ ("IncrementalTint" in recipe):
        inc_temp = anchor_settings.get("IncrementalTemperature")
        inc_tint = anchor_settings.get("IncrementalTint")
        if isinstance(inc_temp, (int, float)) and isinstance(inc_tint, (int, float)):
            recipe["IncrementalTemperature"] = inc_temp
            recipe["IncrementalTint"] = inc_tint

    return dict(sorted(recipe.items()))


def _stem_of(file_name: str) -> str:
    return Path(file_name).stem.upper()


def _require_unique_photo_stems(photos: list[dict], *, source: str) -> None:
    """Refuse duplicate stems instead of letting a dict or export filename overwrite one."""
    seen: dict[str, str] = {}
    collisions: dict[str, list[str]] = {}
    for photo in photos:
        stem = photo.get("stem")
        if not isinstance(stem, str) or not stem:
            raise ValueError(f"{source} contains a photo without a non-empty stem")
        key = stem.upper()
        if key in seen:
            collisions.setdefault(key, [seen[key]]).append(stem)
        else:
            seen[key] = stem
    if collisions:
        detail = ", ".join(
            f"{key}: {sorted(set(names))}" for key, names in sorted(collisions.items())
        )
        raise ValueError(
            f"{source} contains duplicate photo stems (case-insensitive): {detail}; "
            "rename or remove one file so targets and export files cannot overwrite each other"
        )


def read_anchors_from_lightroom(
    client: LrOpsBridgeClient,
    scenes_data: dict,
    anchor_map: dict[str, str] | None = None,
    *,
    include_crop: bool = False,
    reset_curves: bool = True,
) -> dict:
    """Read calibrated anchor virtual copies from Lightroom and build scene_recipes.json."""
    client.probe()
    normalized_anchors: dict[str, str] = {}
    for key, value in (anchor_map or {}).items():
        if not isinstance(key, str) or not key.strip() or not isinstance(value, str) or not value.strip():
            raise ValueError("Explicit anchor mappings require non-empty scene/stem keys and virtual-copy UUIDs")
        norm_key = key.strip().upper()
        if norm_key in normalized_anchors:
            raise ValueError(f"Duplicate explicit anchor mapping for {norm_key}")
        normalized_anchors[norm_key] = value.strip()

    _require_unique_photo_stems(scenes_data.get("photos", []), source="scenes.json")
    photo_meta_by_stem = {p["stem"].upper(): p for p in scenes_data.get("photos", [])}
    recipes: dict[str, dict] = {}

    for scene in scenes_data.get("scenes", []):
        sid = scene["scene_id"]
        anchor_stem = scene["anchor_stem"].upper()
        vc_uuid = normalized_anchors.get(str(sid).upper()) or normalized_anchors.get(anchor_stem)

        if not vc_uuid:
            raise LrOpsError(
                f"No explicit anchor virtual copy UUID was provided for scene {sid} (anchor={anchor_stem}); "
                "pass --anchor SCENE_ID=<vc_uuid>."
            )

        anchor_snap = client.get_develop_snapshot(vc_uuid)
        anchor_photo = anchor_snap.get("photo") or {}
        if not anchor_photo.get("is_virtual_copy"):
            raise LrOpsError(f"Anchor {vc_uuid} for scene {sid} is not a virtual copy.")
        master_uuid = anchor_photo.get("master_uuid")
        master_snap = client.get_develop_snapshot(master_uuid) if master_uuid else {"settings": {}}

        recipe_settings = extract_recipe_diff(
            anchor_snap.get("settings") or {},
            master_snap.get("settings") or {},
            include_crop=include_crop,
            reset_curves=reset_curves,
        )
        pmeta = photo_meta_by_stem.get(anchor_stem, {})
        recipes[sid] = {
            "scene_id": sid,
            "anchor_stem": anchor_stem,
            "anchor_vc_uuid": vc_uuid,
            "anchor_master_uuid": master_uuid,
            "anchor_copy_name": anchor_photo.get("copy_name", ""),
            "anchor_bv": pmeta.get("bv"),
            "anchor_iso": pmeta.get("iso"),
            "settings": recipe_settings,
        }

    return {
        "schema_version": "scene-recipes-v1",
        "created_at": time.time(),
        "scenes": recipes,
    }


def _round_ev(val: float) -> float:
    return round(round(val / 0.05) * 0.05, 2)


def _auto_nr_for_iso(iso: int | float | None) -> int | None:
    if not isinstance(iso, (int, float)) or iso <= 0:
        return None
    if iso >= 3200:
        return 30
    if iso >= 1600:
        return 25
    if iso >= 800:
        return 20
    return 12


def _apply_overrides(settings: dict, override: dict, recipe_settings: dict) -> tuple[dict, dict | None]:
    out = dict(settings)
    crop_spec = None
    for k, v in override.items():
        if k == "crop":
            if not isinstance(v, dict):
                raise ValueError(f"override 'crop' must be a dict, got {type(v).__name__}")
            crop_spec = dict(v)
            continue
        if k.endswith("_delta"):
            base_k = k[:-6]
            cur = out.get(base_k, 0.0)
            if isinstance(cur, (int, float)) and isinstance(v, (int, float)):
                out[base_k] = round(float(cur) + float(v), 4)
            continue
        out[k] = v

    # Keep Temperature/Tint paired if an override touches only one axis
    if ("Temperature" in out) ^ ("Tint" in out):
        other = "Tint" if "Temperature" in out else "Temperature"
        if other in recipe_settings:
            out[other] = recipe_settings[other]
    return out, crop_spec


def build_sync_plan(
    scenes_data: dict,
    recipes_data: dict,
    catalog_photos: list[dict],
    marks_by_uuid: dict[str, dict] | None = None,
    *,
    flag_filter: str = "pick",
    stems_filter: set[str] | None = None,
    auto_exposure: bool = False,
    max_exp_delta: float = 0.35,
    auto_nr: bool = False,
    overrides: dict | None = None,
    target_vcs: dict[str, str] | None = None,
) -> dict:
    """Build a deterministic per-photo batch sync plan linking Catalog records to scene recipes."""
    marks_by_uuid = marks_by_uuid or {}
    overrides = {k.upper(): v for k, v in (overrides or {}).items()}
    normalized_targets: dict[str, str] = {}
    for stem_key, selected_uuid in (target_vcs or {}).items():
        if not isinstance(stem_key, str):
            raise ValueError("Explicit target mapping stems must be strings")
        norm_key = stem_key.upper()
        if not norm_key or not isinstance(selected_uuid, str) or not selected_uuid.strip():
            raise ValueError("Explicit target mappings require non-empty STEM and virtual-copy UUID values")
        if norm_key in normalized_targets:
            raise ValueError(f"Duplicate explicit target mapping for stem {norm_key}")
        normalized_targets[norm_key] = selected_uuid.strip()
    target_vcs = normalized_targets
    recipes = recipes_data.get("scenes") or {}
    _require_unique_photo_stems(scenes_data.get("photos", []), source="scenes.json")
    scene_photo_by_stem = {p["stem"].upper(): p for p in scenes_data.get("photos", [])}
    unknown_target_stems = sorted(set(target_vcs) - set(scene_photo_by_stem))
    if unknown_target_stems:
        raise ValueError(f"--target-vc contains stems absent from scenes.json: {unknown_target_stems}")

    masters_by_stem: dict[str, dict] = {}
    vcs_by_master: dict[str, list[dict]] = {}
    duplicate_masters: dict[str, list[str]] = {}
    for p in catalog_photos:
        if p.get("is_virtual_copy"):
            muid = p.get("master_uuid")
            if muid:
                vcs_by_master.setdefault(muid, []).append(p)
        else:
            stem = _stem_of(p["file_name"])
            previous = masters_by_stem.get(stem)
            if previous is not None and previous.get("uuid") != p.get("uuid"):
                duplicate_masters.setdefault(stem, []).extend(
                    [previous.get("file_name", ""), p.get("file_name", "")]
                )
            masters_by_stem[stem] = p
    if duplicate_masters:
        detail = ", ".join(
            f"{stem}: {sorted(set(names))}" for stem, names in sorted(duplicate_masters.items())
        )
        raise ValueError(
            f"Catalog contains multiple master photos with the same stem: {detail}; "
            "refusing to choose one or overwrite a shared export filename"
        )

    norm_stems = {s.upper() for s in stems_filter} if stems_filter else None
    items: list[dict] = []
    skipped: list[dict] = []

    for pmeta in scenes_data.get("photos", []):
        stem = pmeta["stem"].upper()
        if norm_stems and stem not in norm_stems:
            continue
        master = masters_by_stem.get(stem)
        if not master:
            skipped.append({"stem": stem, "reason": "not_in_catalog"})
            continue

        muid = master["uuid"]
        mark_info = marks_by_uuid.get(muid) or {}
        flag = mark_info.get("flag") or master.get("flag") or "unflagged"
        if flag_filter != "all" and flag != flag_filter:
            continue

        sid = pmeta.get("scene_id")
        recipe = recipes.get(sid)
        if not recipe:
            skipped.append({"stem": stem, "scene_id": sid, "reason": "missing_scene_recipe"})
            continue

        existing_vcs = vcs_by_master.get(muid, [])
        vc_uuid = target_vcs.get(stem)
        matches = [vc for vc in existing_vcs if vc.get("uuid") == vc_uuid] if vc_uuid else []
        selected_vc = matches[0] if len(matches) == 1 else None
        if vc_uuid and len(matches) != 1:
            skipped.append({
                "stem": stem,
                "scene_id": sid,
                "master_uuid": muid,
                "vc_uuid": vc_uuid,
                "reason": "selected_virtual_copy_not_unique_for_master",
            })
            continue
        if selected_vc is not None and selected_vc.get("edit_protected") is not False:
            skipped.append({
                "stem": stem,
                "scene_id": sid,
                "master_uuid": muid,
                "vc_uuid": vc_uuid,
                "reason": "selected_virtual_copy_protected_or_missing_protection_state",
            })
            continue
        # Existing virtual copies are never selected by list order or display name.
        # A missing UUID remains unresolved until the caller explicitly selects one.

        base_settings = dict(recipe.get("settings") or {})
        settings = dict(base_settings)

        if auto_exposure and pmeta.get("bv") is not None and recipe.get("anchor_bv") is not None:
            delta = (float(recipe["anchor_bv"]) - float(pmeta["bv"])) * 0.25
            delta = max(-max_exp_delta, min(max_exp_delta, delta))
            base_exp = float(settings.get("Exposure2012", 0.0))
            settings["Exposure2012"] = _round_ev(base_exp + delta)

        if auto_nr and "LuminanceSmoothing" in settings:
            nr = _auto_nr_for_iso(pmeta.get("iso"))
            if nr is not None:
                settings["LuminanceSmoothing"] = nr

        crop_spec = None
        if stem in overrides:
            settings, crop_spec = _apply_overrides(settings, overrides[stem], base_settings)

        settings = dict(sorted(settings.items()))
        recipe_sig = {"settings": settings, "crop_spec": crop_spec} if crop_spec is not None else settings
        items.append({
            "stem": stem,
            "file_name": master["file_name"],
            "scene_id": sid,
            "flag": flag,
            "master_uuid": muid,
            "vc_uuid": vc_uuid,
            "needs_vc": vc_uuid is None,
            "requires_explicit_target": vc_uuid is None,
            "bv": scene_photo_by_stem.get(stem, {}).get("bv"),
            "iso": scene_photo_by_stem.get(stem, {}).get("iso"),
            "orientation_hint": exif_to_lr_orientation(pmeta.get("orientation")),
            "dimensions_hint": [master.get("width", 0), master.get("height", 0)],
            "crop_spec": crop_spec,
            "recipe_hash": _canonical_hash(recipe_sig),
            "settings": settings,
        })

    return {
        "schema_version": "sync-plan-v1",
        "created_at": time.time(),
        "flag_filter": flag_filter,
        "item_count": len(items),
        "skipped_count": len(skipped),
        "items": items,
        "skipped": skipped,
    }


def _load_state(state_path: Path) -> dict:
    if state_path.is_file():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {"schema_version": "sync-state-v1", "items": {}}


def _save_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(state, ensure_ascii=False, indent=2))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, state_path)
    try:
        directory_fd = os.open(state_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError:
        # Some platforms/filesystems do not allow syncing directory handles.
        pass


def _pending_batches(state: dict) -> list[dict]:
    pending: list[dict] = []
    primary = state.get("pending_batch")
    if isinstance(primary, dict):
        pending.append(primary)
    extras = state.get("pending_batches") or []
    if isinstance(extras, list):
        known_ids = {item.get("request_id") for item in pending}
        for item in extras:
            if not isinstance(item, dict) or item.get("request_id") in known_ids:
                continue
            pending.append(item)
            known_ids.add(item.get("request_id"))
    return pending


def _set_pending_batches(state: dict, batches: list[dict]) -> None:
    if not batches:
        state.pop("pending_batch", None)
        state.pop("pending_batches", None)
        return
    state["pending_batch"] = batches[0]
    if len(batches) > 1:
        state["pending_batches"] = batches[1:]
    else:
        state.pop("pending_batches", None)


def _append_pending_batch(state: dict, pending: dict) -> None:
    batches = _pending_batches(state)
    if any(item.get("request_id") == pending.get("request_id") for item in batches):
        raise LrOpsError("A pending batch already uses this request_id")
    batches.append(pending)
    _set_pending_batches(state, batches)


def _remove_pending_batch(state: dict, pending: dict) -> None:
    request_id = pending.get("request_id")
    batches = [item for item in _pending_batches(state) if item.get("request_id") != request_id]
    _set_pending_batches(state, batches)


def _bind_state_to_client(client: LrOpsBridgeClient, state: dict, state_path: Path) -> None:
    if not client.catalog_identity or not client.access_mode:
        raise LrOpsError("Stateful Lightroom operations require a probed Catalog identity and access mode")
    current = {
        "catalog_identity": client.catalog_identity,
        "access_mode": client.access_mode,
    }
    previous = state.get("binding")
    if previous and previous != current:
        raise LrOpsError(
            "This state file is bound to a different Lightroom Catalog or access mode; "
            "use a separate state file for the active target."
        )
    if not previous:
        state["binding"] = current
        _save_state(state_path, state)


def _run_persisted_batch(
    client: LrOpsBridgeClient,
    state: dict,
    state_path: Path,
    pending: dict,
) -> tuple[list[dict] | None, str | None]:
    """Submit or reconcile a durable payload without changing its ID or contents."""
    status = pending.get("status")
    if status == "interrupted" or (
        pending.get("job_status") == "interrupted" and pending.get("terminal_unknown") is True
    ):
        return None, "interrupted"
    if status == "completed":
        return pending.get("results") or [], None
    if status == "failed":
        return pending.get("results") or [], "failed"
    if status == "prepared":
        pending["status"] = "submitting"
        pending["submission_started_at"] = time.time()
        _save_state(state_path, state)
        submit = True
    else:
        submit = False

    def _persist_job_id(job_id: str) -> None:
        pending["job_id"] = job_id
        pending["status"] = "submitted"
        pending["submitted_at"] = pending.get("submitted_at") or time.time()
        _save_state(state_path, state)

    try:
        results = client.run_batch(
            pending["payload"],
            submit=submit,
            allow_create_if_missing=(
                not submit
                and not pending.get("job_id")
                and status in ("submitting", "unknown")
                and not pending.get("terminal_unknown")
                and pending.get("job_status") != "interrupted"
            ),
            on_job_id=_persist_job_id,
        )
    except BatchExecutionError as exc:
        pending["status"] = "failed"
        pending["results"] = exc.results_so_far
        pending["failed_at_index"] = exc.failed_at_index
        pending["error"] = str(exc)
        pending["finished_at"] = time.time()
        _save_state(state_path, state)
        return exc.results_so_far, "failed"
    except BatchUnknownError as exc:
        pending["status"] = "interrupted" if exc.job_status == "interrupted" else "unknown"
        pending["job_id"] = exc.job_id or pending.get("job_id")
        pending["job_status"] = exc.job_status
        pending["terminal_unknown"] = exc.terminal
        pending["unknown_reason"] = str(exc)
        _save_state(state_path, state)
        return None, pending["status"]
    except Exception as exc:
        # This helper is reached only after the durable submission marker is saved.
        # Any unexpected transport/runtime error is therefore reconciled, never posted again.
        pending["status"] = "unknown"
        pending["unknown_reason"] = f"Batch outcome requires reconciliation: {exc}"
        _save_state(state_path, state)
        return None, "unknown"

    pending["status"] = "completed"
    pending["results"] = results
    pending["finished_at"] = time.time()
    _save_state(state_path, state)
    return results, None


def _check_pending_binding(client: LrOpsBridgeClient, pending: dict) -> None:
    params = (pending.get("payload") or {}).get("params") or {}
    if params.get("expected_catalog_identity") != client.catalog_identity:
        raise LrOpsError(
            "Pending batch Catalog identity does not match the active Lightroom Catalog; "
            "the batch was not submitted or reconciled."
        )
    if params.get("expected_access_mode") != client.access_mode:
        raise LrOpsError(
            "Pending batch access mode does not match the active Lightroom mode; "
            "the batch was not submitted or reconciled."
        )


def _result_blocks_apply(entry: dict) -> bool:
    data = entry.get("data") if isinstance(entry, dict) else None
    return (
        not isinstance(entry, dict)
        or entry.get("ok") is not True
        or not isinstance(data, dict)
        or data.get("status") == "conflict"
        or data.get("applied") is False
        or data.get("after_pending") is True
    )


def _readback_mismatches(requested: dict, actual: dict) -> list[dict]:
    return [
        {"key": key, "requested": value, "actual": actual.get(key)}
        for key, value in requested.items()
        if key not in actual or not _same_setting_value(actual.get(key), value)
    ]


def _save_jpeg_bytes(
    rgb: Image.Image,
    quality: int,
    icc: bytes | None,
    exif_bytes: bytes | None,
) -> bytes:
    buf = io.BytesIO()
    save_kw: dict = {
        "format": "JPEG",
        "quality": quality,
        "optimize": True,
        "subsampling": 2,
    }
    if icc:
        save_kw["icc_profile"] = icc
    if exif_bytes:
        save_kw["exif"] = exif_bytes
    rgb.save(buf, **save_kw)
    return buf.getvalue()


def _binary_search_quality(
    rgb: Image.Image,
    target_bytes: int,
    lo: int,
    hi: int,
    icc: bytes | None,
    exif_bytes: bytes | None,
) -> tuple[bytes, int] | None:
    best: tuple[bytes, int] | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = _save_jpeg_bytes(rgb, mid, icc, exif_bytes)
        if len(candidate) <= target_bytes:
            best = (candidate, mid)
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _encode_jpeg_under_bytes(
    src_bytes: bytes,
    target_bytes: int,
    *,
    min_quality: int = 68,
    allow_downscale: bool = True,
    min_long_edge: int = 2048,
) -> tuple[bytes, int | None, list[int]]:
    """Compress/downscale JPEG smoothly so output bytes <= target_bytes while preserving ICC/EXIF."""
    with Image.open(io.BytesIO(src_bytes)) as dim_im:
        orig_dims = [dim_im.width, dim_im.height]
    if len(src_bytes) <= target_bytes:
        return src_bytes, None, orig_dims

    with Image.open(io.BytesIO(src_bytes)) as src:
        icc = src.info.get("icc_profile")
        exif_bytes = src.info.get("exif")
        rgb = src.convert("RGB")

    # 1. Try full resolution within [min_quality, 95]
    hit = _binary_search_quality(rgb, target_bytes, min_quality, 95, icc, exif_bytes)
    if hit is not None:
        return hit[0], hit[1], [rgb.width, rgb.height]

    # 2. Step down resolution cleanly if allowed so image stays crisp instead of blocky
    if allow_downscale:
        cur_long = max(rgb.size)
        while cur_long > min_long_edge:
            next_long = max(min_long_edge, int(round(cur_long * 0.85)))
            if next_long >= cur_long:
                break
            scale = next_long / max(rgb.size)
            resized = rgb.resize(
                (max(1, int(round(rgb.width * scale))), max(1, int(round(rgb.height * scale)))),
                Image.Resampling.LANCZOS,
            )
            hit = _binary_search_quality(resized, target_bytes, max(min_quality, 74), 92, icc, exif_bytes)
            if hit is not None:
                return hit[0], hit[1], [resized.width, resized.height]
            cur_long = next_long
        # Keep last resized image for fallback quality search if still over target
        if max(rgb.size) > min_long_edge:
            scale = min_long_edge / max(rgb.size)
            rgb = rgb.resize(
                (max(1, int(round(rgb.width * scale))), max(1, int(round(rgb.height * scale)))),
                Image.Resampling.LANCZOS,
            )

    # 3. Last resort: allow lower quality down to 30
    hit = _binary_search_quality(rgb, target_bytes, 30, max(30, min_quality - 1), icc, exif_bytes)
    if hit is not None:
        return hit[0], hit[1], [rgb.width, rgb.height]
    fallback = _save_jpeg_bytes(rgb, 30, icc, exif_bytes)
    return fallback, 30, [rgb.width, rgb.height]


def _export_atomic(
    client: LrOpsBridgeClient,
    vc_uuid: str,
    dest_path: Path,
    *,
    max_edge: int = 0,
    reencode_quality: int | None = None,
    max_file_kb: int | None = None,
    min_quality: int = 68,
    keep_resolution: bool = False,
    resume_job_id: str | None = None,
    on_job_id=None,
    on_job_abandoned=None,
) -> dict:
    resumed_job_id: str | None = None

    def _submit_new() -> dict:
        return client.export_preview(vc_uuid, long_edge=max_edge, on_job_id=on_job_id)

    def _abandon(job_id: str, reason) -> None:
        if on_job_abandoned is not None:
            on_job_abandoned(job_id, reason)

    res = None
    if resume_job_id:
        try:
            res = client.resume_export(resume_job_id)
            resumed_job_id = resume_job_id
        except JobTerminalError as exc:
            # Interrupted/terminal jobs are unrecoverable. A new export job is
            # safe because export does not write to the Catalog.
            _abandon(resume_job_id, exc)
    if res is None:
        res = _submit_new()

    out_ref = res.get("output_ref")
    if not out_ref and resumed_job_id is not None:
        _abandon(
            resumed_job_id,
            JobFailed(
                f"export job {resumed_job_id} finished without output_ref",
                job_id=resumed_job_id,
                job_status="done",
            ),
        )
        resumed_job_id = None
        res = _submit_new()
        out_ref = res.get("output_ref")
    if not out_ref:
        raise LrOpsError(f"export_preview returned no output_ref for {vc_uuid}")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_path.stem}.", suffix=".tmp", dir=str(dest_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        client.fetch_output(out_ref, tmp_path)
        if tmp_path.stat().st_size == 0 and resumed_job_id is not None:
            _abandon(
                resumed_job_id,
                JobFailed(
                    f"export job {resumed_job_id} produced an empty output",
                    job_id=resumed_job_id,
                    job_status="done",
                ),
            )
            resumed_job_id = None
            res = _submit_new()
            out_ref = res.get("output_ref")
            if not out_ref:
                raise LrOpsError(f"export_preview returned no output_ref for {vc_uuid}")
            client.fetch_output(out_ref, tmp_path)
        if tmp_path.stat().st_size == 0:
            raise LrOpsError(f"export_preview returned an empty file for {vc_uuid}")
        quality_used: int | None = None

        if max_file_kb is not None:
            raw_bytes = tmp_path.read_bytes()
            encoded, quality_used, _ = _encode_jpeg_under_bytes(
                raw_bytes,
                max_file_kb * 1000,
                min_quality=min_quality,
                allow_downscale=not keep_resolution,
            )
            if encoded is not raw_bytes:
                tmp_path.write_bytes(encoded)
        elif reencode_quality is not None:
            with Image.open(tmp_path) as im:
                rgb = im.convert("RGB")
                icc = im.info.get("icc_profile")
                exif_bytes = im.info.get("exif")
                encoded = _save_jpeg_bytes(rgb, reencode_quality, icc, exif_bytes)
            tmp_path.write_bytes(encoded)
            quality_used = reencode_quality

        with Image.open(tmp_path) as verify_im:
            verify_im.verify()
        with Image.open(tmp_path) as dim_im:
            dimensions = [dim_im.width, dim_im.height]
        payload = tmp_path.read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        os.replace(tmp_path, dest_path)
        result = {
            "output_path": str(dest_path),
            "bytes": len(payload),
            "kb": round(len(payload) / 1024.0, 1),
            "quality_used": quality_used,
            "sha256": digest,
            "dimensions": dimensions,
        }
        if resumed_job_id is not None:
            result["resumed_job_id"] = resumed_job_id
        return result
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def apply_anchor_settings(
    client: LrOpsBridgeClient,
    settings: dict,
    *,
    vc_uuid: str,
    request_id: str,
    state_path: Path,
    render_path: Path | None = None,
    render_max_edge: int = 1600,
) -> dict:
    """Apply settings to one explicitly selected anchor VC with durable reconciliation."""
    if not vc_uuid:
        raise ValueError("An exact virtual-copy UUID is required; implicit selection and copy creation are disabled")
    try:
        uuid.UUID(request_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("apply-anchor request_id must be a caller-supplied UUID") from exc

    client.probe()
    state_path = Path(state_path)
    state = _load_state(state_path)
    _bind_state_to_client(client, state, state_path)
    pending = state.get("pending_batch")
    if pending:
        if pending.get("kind") != "anchor" or pending.get("request_id") != request_id:
            raise LrOpsError(
                "The state file contains another pending batch. Reconcile it with its original request_id "
                "before starting apply-anchor."
            )
        if pending.get("operation_fingerprint") != _canonical_hash({"vc_uuid": vc_uuid, "settings": settings}):
            raise LrOpsError(
                "This request_id is already bound to different apply-anchor arguments; "
                "reuse the original arguments to reconcile it."
            )
        _check_pending_binding(client, pending)
        if pending.get("response") is not None:
            return pending["response"]
        resolved_uuid = pending.get("target_vc_uuid")
        effective = pending.get("requested_settings") or {}
        actual_copy_name = pending.get("copy_name") or ""
    else:
        resolved_uuid = vc_uuid
        snap = client.get_develop_snapshot(resolved_uuid)
        photo_info = snap.get("photo") or {}
        before_settings = snap.get("settings") or {}
        if not photo_info.get("is_virtual_copy"):
            raise LrOpsError(f"Refusing to modify master photo {resolved_uuid}")
        if photo_info.get("edit_protected") is not False:
            raise LrOpsError(
                f"Refusing to modify virtual copy {resolved_uuid}: it is protected or lacks explicit protection state."
            )
        actual_copy_name = photo_info.get("copy_name") or ""

        effective = {k: v for k, v in settings.items() if k != "crop"}
        if "crop" in settings:
            crop_spec = settings["crop"]
            if not isinstance(crop_spec, dict):
                raise ValueError("settings['crop'] must be a dict")
            disp_w = photo_info.get("width") or 0
            disp_h = photo_info.get("height") or 0
            lr_ori = before_settings.get("orientation") or "AB"
            effective.update(compute_lr_crop(crop_spec, disp_width=disp_w, disp_height=disp_h, lr_orientation=lr_ori))

        validate_wb_patch(effective, before_settings)
        if not client.catalog_identity or not client.access_mode:
            raise LrOpsError("Cannot apply anchor settings without a probed Catalog identity and access mode")
        nested_request_id = str(uuid.uuid4())
        nested_params = {
            "photo_uuid": resolved_uuid,
            "settings": effective,
            "request_id": nested_request_id,
            "expected_catalog_identity": client.catalog_identity,
            "expected_access_mode": client.access_mode,
            "require_in_place_guard": True,
            "field_guard_v1": True,
            "expected_settings_snapshot": before_settings,
        }
        payload = client.make_batch_payload([{
            "command": "apply_candidate",
            "params": nested_params,
        }], request_id)
        pending = {
            "kind": "anchor",
            "request_id": request_id,
            "payload": payload,
            "status": "prepared",
            "target_vc_uuid": resolved_uuid,
            "copy_name": actual_copy_name,
            "requested_settings": effective,
            "operation_fingerprint": _canonical_hash({"vc_uuid": resolved_uuid, "settings": settings}),
            "created_at": time.time(),
        }
        state["pending_batch"] = pending
        _save_state(state_path, state)

    results, run_status = _run_persisted_batch(client, state, state_path, pending)
    if run_status == "unknown":
        return {
            "ok": False,
            "status": "unknown",
            "request_id": request_id,
            "job_id": pending.get("job_id"),
            "message": pending.get("unknown_reason"),
            "state_path": str(state_path),
        }

    if run_status == "interrupted":
        try:
            current = client.get_develop_snapshot(resolved_uuid)
            photo = current.get("photo") or {}
            current_settings = current.get("settings") or {}
            if not photo.get("is_virtual_copy") or photo.get("edit_protected") is not False:
                mismatches = [{
                    "key": "edit_protected",
                    "requested": False,
                    "actual": photo.get("edit_protected"),
                }]
            else:
                mismatches = _readback_mismatches(effective, current_settings)
            status = "matched_current" if not mismatches else "needs_reconciliation"
            pending["current_state_reconciliation"] = {
                "reason": "job_interrupted",
                "at": time.time(),
                "photo": {
                    "uuid": photo.get("uuid"),
                    "is_virtual_copy": photo.get("is_virtual_copy"),
                    "edit_protected": photo.get("edit_protected"),
                },
                "mismatches": mismatches,
            }
        except Exception as exc:
            status = "needs_reconciliation"
            mismatches = [{"key": "readback", "error": str(exc)}]
            pending["current_state_reconciliation"] = {
                "reason": "job_interrupted_readback_error",
                "at": time.time(),
                "error": str(exc),
            }
        response = {
            "ok": status == "matched_current",
            "status": status,
            "request_id": request_id,
            "vc_uuid": resolved_uuid,
            "copy_name": actual_copy_name,
            "applied_keys": [],
            "mismatches_count": len(mismatches),
            "mismatches": mismatches,
            "message": "The interrupted batch was never replayed; current settings were read back for review.",
            "state_path": str(state_path),
        }
        pending["status"] = "interrupted_reconciled" if status == "matched_current" else "needs_reconciliation"
        pending["response"] = response
        pending["finished_at"] = time.time()
        _save_state(state_path, state)
        return response

    entry = (results or [None])[0]
    data = entry.get("data") if isinstance(entry, dict) else None
    if (run_status == "failed" and not entry) or _result_blocks_apply(entry or {}):
        status = "unknown" if run_status == "failed" and not entry else (
            "conflict" if isinstance(data, dict) and (
            data.get("status") == "conflict" or data.get("applied") is False
            ) else ("failed" if not entry or entry.get("ok") is not True else "needs_reconciliation")
        )
        response = {
            "ok": False,
            "status": status,
            "request_id": request_id,
            "vc_uuid": resolved_uuid,
            "copy_name": actual_copy_name,
            "applied_keys": sorted(effective.keys()),
            "message": pending.get("error") or "Nested apply result does not confirm an applied write.",
            "state_path": str(state_path),
        }
        pending["status"] = status
        pending["response"] = response if status in ("conflict", "failed") else None
        if status == "unknown":
            response.update(job_id=pending.get("job_id"), message=pending.get("error") or "Batch write result is unknown.")
            pending["unknown_reason"] = response["message"]
        _save_state(state_path, state)
        return response

    after_snap = client.get_develop_snapshot(resolved_uuid)
    after_photo = after_snap.get("photo") or {}
    after_settings = after_snap.get("settings") or {}
    if not after_photo.get("is_virtual_copy") or after_photo.get("edit_protected") is not False:
        mismatches = [{"key": "edit_protected", "requested": False, "actual": after_photo.get("edit_protected")}]
    else:
        mismatches = _readback_mismatches(effective, after_settings)
    if mismatches:
        status = "needs_reconciliation"
    else:
        status = "applied"

    render_info = None
    if status == "applied" and render_path is not None:
        render_info = _export_atomic(
            client,
            resolved_uuid,
            Path(render_path),
            max_edge=render_max_edge,
            reencode_quality=88,
        )

    response = {
        "ok": status == "applied",
        "status": status,
        "request_id": request_id,
        "vc_uuid": resolved_uuid,
        "copy_name": actual_copy_name,
        "applied_keys": sorted(effective.keys()) if status == "applied" else [],
        "white_balance": after_settings.get("WhiteBalance"),
        "mismatches_count": len(mismatches),
        "mismatches": mismatches,
        "render": render_info,
        "state_path": str(state_path),
    }
    pending["status"] = status
    pending["response"] = response if status == "applied" else None
    pending["readback_mismatches"] = mismatches
    _save_state(state_path, state)
    return response


def execute_sync(
    client: LrOpsBridgeClient | None,
    plan: dict,
    state_path: Path,
    *,
    output_dir: Path | None = None,
    batch_size: int = 12,
    apply_only: bool = False,
    export_only: bool = False,
    stems_filter: set[str] | None = None,
    dry_run: bool = False,
    max_edge: int = 0,
    reencode_quality: int | None = None,
    max_file_kb: int | None = None,
    min_quality: int = 68,
    keep_resolution: bool = False,
    force_reapply: bool = False,
    force_reexport: bool = False,
    progress_stream=None,
) -> dict:
    """Execute or dry-run the batch sync plan serially with per-chunk persistence."""
    if apply_only and export_only:
        raise ValueError("apply_only and export_only cannot both be True")
    if not 1 <= batch_size <= min(32, MAX_BATCH_COMMANDS):
        raise ValueError(f"batch_size must be between 1 and {min(32, MAX_BATCH_COMMANDS)}")
    if max_file_kb is not None and max_file_kb < 20:
        raise ValueError("max_file_kb must be >= 20")

    state_path = Path(state_path)
    state = _load_state(state_path)
    state_items: dict[str, dict] = state.setdefault("items", {})
    conflict_migration_changed = False
    last_batch = state.get("last_batch")
    if isinstance(last_batch, dict):
        saved_entries = last_batch.get("entries") or []
        saved_results = last_batch.get("results") or []
        for index, meta in enumerate(saved_entries):
            if not isinstance(meta, dict) or index >= len(saved_results):
                continue
            entry = saved_results[index]
            data = entry.get("data") if isinstance(entry, dict) else None
            if not isinstance(data, dict) or not (data.get("status") == "conflict" or data.get("applied") is False):
                continue
            rec = state_items.get(meta.get("stem"))
            if rec is not None and not rec.get("conflict_recipe_hash") and meta.get("recipe_hash"):
                rec["conflict_recipe_hash"] = meta["recipe_hash"]
                rec["conflict_request_id"] = last_batch.get("request_id")
                rec["conflict_at"] = last_batch.get("finished_at") or time.time()
                rec["conflict_reason"] = {
                    "status": data.get("status"),
                    "code": data.get("code"),
                    "conflicts": data.get("conflicts"),
                }
                rec["status"] = "conflict_requires_review"
                rec.pop("applied_hash", None)
                conflict_migration_changed = True
    if conflict_migration_changed and not dry_run:
        _save_state(state_path, state)
    norm_filter = {s.upper() for s in stems_filter} if stems_filter else None
    sync_fingerprint = _canonical_hash({
        "plan": plan,
        "stems_filter": sorted(norm_filter) if norm_filter is not None else None,
        "batch_size": batch_size,
        "apply_only": apply_only,
        "export_only": export_only,
        "force_reapply": force_reapply,
    })
    export_spec_hash = _canonical_hash({
        "max_edge": max_edge,
        "reencode_quality": reencode_quality,
        "max_file_kb": max_file_kb,
        "min_quality": min_quality,
        "keep_resolution": keep_resolution,
    })

    target_items = [
        it for it in plan.get("items", [])
        if not norm_filter or it["stem"].upper() in norm_filter
    ]
    seen_plan_stems: dict[str, str] = {}
    duplicate_plan_stems: set[str] = set()
    for it in target_items:
        stem = it.get("stem")
        if not isinstance(stem, str) or not stem:
            raise ValueError("Every sync plan item requires a non-empty stem")
        key = stem.upper()
        if key in seen_plan_stems:
            duplicate_plan_stems.add(key)
        seen_plan_stems[key] = stem
    if duplicate_plan_stems:
        raise ValueError(
            "Sync plan contains duplicate stems (case-insensitive): "
            f"{sorted(duplicate_plan_stems)}; refusing to let export files overwrite each other"
        )

    def _resolve_vc(it: dict) -> str | None:
        rec = state_items.get(it["stem"], {})
        planned_uuid = it.get("vc_uuid")
        state_uuid = rec.get("vc_uuid")
        if planned_uuid and state_uuid and planned_uuid != state_uuid:
            raise LrOpsError(
                f"Plan target for {it['stem']} changed from state UUID {state_uuid} to {planned_uuid}; "
                "use a separate state file for a different explicit target."
            )
        if planned_uuid:
            return planned_uuid
        if state_uuid and rec.get("target_selected_explicitly") is True:
            return state_uuid
        return None

    def _is_conflict_blocked(it: dict) -> bool:
        rec = state_items.get(it["stem"], {})
        return rec.get("conflict_recipe_hash") == it["recipe_hash"] or (
            rec.get("status") == "conflict" and not rec.get("conflict_recipe_hash")
        )

    def _is_needs_review_blocked(it: dict) -> bool:
        rec = state_items.get(it["stem"], {})
        review_vc_uuid = rec.get("needs_review_vc_uuid")
        if review_vc_uuid:
            return _resolve_vc(it) == review_vc_uuid
        return rec.get("needs_review_recipe_hash") == it["recipe_hash"]

    def _is_write_blocked(it: dict) -> bool:
        return _is_conflict_blocked(it) or _is_needs_review_blocked(it)

    def _has_verified_recipe_state(it: dict) -> bool:
        rec = state_items.get(it["stem"], {})
        return (
            rec.get("applied_hash") == it["recipe_hash"]
            or rec.get("matched_current_recipe_hash") == it["recipe_hash"]
        )

    def _needs_apply(it: dict) -> bool:
        if export_only:
            return False
        rec = state_items.get(it["stem"], {})
        if force_reapply:
            return True
        if _is_write_blocked(it) or rec.get("matched_current_recipe_hash") == it["recipe_hash"]:
            return False
        return rec.get("applied_hash") != it["recipe_hash"]

    def _needs_export(it: dict) -> bool:
        if apply_only or output_dir is None:
            return False
        rec = state_items.get(it["stem"], {})
        # Lightroom export always reads the current VC. Do not bypass a
        # conflict/review block or label its pixels as this recipe unless the
        # state proves that the exact recipe was applied or matched by readback.
        if _is_write_blocked(it):
            return False
        if (export_only or force_reexport) and not _has_verified_recipe_state(it):
            return False
        if force_reexport or _needs_apply(it):
            return True
        out_path = Path(output_dir) / f"{it['stem']}.jpg"
        return not (
            rec.get("exported_hash") == it["recipe_hash"]
            and rec.get("export_spec_hash") == export_spec_hash
            and out_path.is_file()
        )

    vc_needed = [it for it in target_items if _resolve_vc(it) is None]
    apply_needed = [it for it in target_items if _needs_apply(it)]
    export_needed = [it for it in target_items if _needs_export(it)]

    if dry_run:
        conflict_blocked_stems = [
            it["stem"] for it in target_items
            if not export_only
            and not force_reapply
            and _is_conflict_blocked(it)
        ]
        needs_review_stems = [
            it["stem"] for it in target_items
            if not export_only and not force_reapply and _is_needs_review_blocked(it)
        ]
        matched_current_stems = [
            it["stem"] for it in target_items
            if not export_only
            and not force_reapply
            and state_items.get(it["stem"], {}).get("matched_current_recipe_hash") == it["recipe_hash"]
        ]
        return {
            "ok": True,
            "dry_run": True,
            "target_count": len(target_items),
            "vc_without_explicit_target": len(vc_needed),
            "to_apply": len(apply_needed),
            "to_export": len(export_needed),
            "conflict_blocked_stems": conflict_blocked_stems,
            "needs_review_stems": needs_review_stems,
            "matched_current_stems": matched_current_stems,
            "sample_stems": [x["stem"] for x in target_items[:15]],
        }

    if client is None:
        raise ValueError("Live bridge client is required when dry_run=False")
    client.probe()
    _bind_state_to_client(client, state, state_path)
    t_sync_start = time.monotonic()
    last_log_t = t_sync_start

    def _record_progress(phase: str, done: int, total: int, *, force_log: bool = False, extra: str = "") -> None:
        nonlocal last_log_t
        now_m = time.monotonic()
        elapsed = max(0.0, now_m - t_sync_start)
        eta = round((elapsed / done) * (total - done), 1) if done > 0 and total > done else 0.0
        state["progress"] = {
            "phase": phase,
            "done": done,
            "total": total,
            "mismatches": len(mismatches_report) if phase != "create_vc" else 0,
            "elapsed_sec": round(elapsed, 1),
            "eta_sec": eta,
            "updated_at": time.time(),
        }
        if progress_stream is not None and (force_log or (now_m - last_log_t) >= 30.0):
            last_log_t = now_m
            eta_str = f" eta={int(eta // 60)}m{int(eta % 60):02d}s" if eta > 0 else ""
            suffix = f" {extra}" if extra else ""
            progress_stream.write(
                f"[scene_batch sync] phase={phase} {done}/{total} elapsed={int(elapsed)}s{eta_str}{suffix}\n"
            )
            progress_stream.flush()

    mismatches_report: list[dict] = []
    applied_count = 0
    matched_current_count = 0
    skipped_protected: list[str] = []
    failed_stems_this_run: set[str] = set()
    export_failed_stems: set[str] = set()
    export_errors: dict[str, dict] = {}
    conflicts_this_run: set[str] = set()

    def _consume_pending_batch(pending: dict) -> dict:
        nonlocal applied_count, matched_current_count
        results, run_status = _run_persisted_batch(client, state, state_path, pending)
        request_id = pending.get("request_id")
        if run_status == "unknown":
            return {
                "ok": False,
                "status": "unknown",
                "request_id": request_id,
                "job_id": pending.get("job_id"),
                "message": pending.get("unknown_reason"),
                "blocked_stems": sorted({meta.get("stem") for meta in pending.get("entries", []) if meta.get("stem")}),
                "can_continue": True,
                "state_path": str(state_path),
            }

        conflicts: list[str] = []
        failures: list[str] = []
        needs_review: list[dict] = []
        matched_current: list[str] = []
        reconciliation: list[dict] = []
        entries = pending.get("entries") or []

        def _record_current_state(meta: dict, reason: str) -> tuple[bool, bool]:
            """Record a fresh snapshot without claiming the saved job applied it."""
            nonlocal matched_current_count
            stem = meta["stem"]
            vc_uuid = meta["vc_uuid"]
            requested = meta.get("settings") or {}
            rec = state_items.setdefault(stem, {"master_uuid": meta.get("master_uuid"), "vc_uuid": vc_uuid})
            rec["vc_uuid"] = vc_uuid
            rec["last_batch_request_id"] = request_id
            try:
                after_snap = client.get_develop_snapshot(vc_uuid)
            except Exception as exc:
                rec.pop("applied_hash", None)
                rec.pop("matched_current_recipe_hash", None)
                rec["needs_review_recipe_hash"] = meta.get("recipe_hash")
                rec["needs_review_vc_uuid"] = vc_uuid
                rec["status"] = "needs_review"
                rec["needs_review_snapshot"] = {
                    "reason": reason,
                    "request_id": request_id,
                    "error": str(exc),
                    "at": time.time(),
                }
                needs_review.append({"stem": stem, "reason": reason, "readback_error": str(exc)})
                return False, True

            photo_info = after_snap.get("photo") or {}
            after_settings = after_snap.get("settings") or {}
            if not photo_info.get("is_virtual_copy") or photo_info.get("edit_protected") is not False:
                field_mismatches = [{
                    "key": "edit_protected",
                    "requested": False,
                    "actual": photo_info.get("edit_protected"),
                }]
            else:
                field_mismatches = _readback_mismatches(requested, after_settings)
            current_values = {key: after_settings.get(key) for key in requested if key in after_settings}
            rec.pop("applied_hash", None)
            rec["current_state_reconciliation"] = {
                "reason": reason,
                "request_id": request_id,
                "at": time.time(),
                "photo": {
                    "uuid": photo_info.get("uuid"),
                    "is_virtual_copy": photo_info.get("is_virtual_copy"),
                    "edit_protected": photo_info.get("edit_protected"),
                },
                "current_values": current_values,
                "mismatches": field_mismatches,
            }
            if not field_mismatches:
                rec["matched_current_recipe_hash"] = meta["recipe_hash"]
                rec.pop("needs_review_recipe_hash", None)
                rec.pop("needs_review_vc_uuid", None)
                rec.pop("conflict_recipe_hash", None)
                rec.pop("conflict_request_id", None)
                rec.pop("conflict_at", None)
                rec.pop("conflict_reason", None)
                rec["status"] = "matched_current"
                matched_current.append(stem)
                matched_current_count += 1
                return True, False

            rec.pop("matched_current_recipe_hash", None)
            rec["needs_review_recipe_hash"] = meta["recipe_hash"]
            rec["needs_review_vc_uuid"] = vc_uuid
            rec["status"] = "needs_review"
            rec["readback_mismatches"] = field_mismatches
            needs_review.append({"stem": stem, "reason": reason, "mismatches": field_mismatches})
            mismatches_report.append({"stem": stem, "mismatches": field_mismatches})
            return False, False

        for idx, meta in enumerate(entries):
            stem = meta["stem"]
            vc_uuid = meta["vc_uuid"]
            requested = meta.get("settings") or {}
            rec = state_items.setdefault(stem, {"master_uuid": meta["master_uuid"], "vc_uuid": vc_uuid})
            rec["vc_uuid"] = vc_uuid
            rec["last_batch_request_id"] = request_id

            if run_status == "interrupted":
                _record_current_state(meta, "job_interrupted")
                reconciliation.append({"stem": stem, "result": "current_state_checked_after_interruption"})
                continue

            if results is None or idx >= len(results):
                if run_status == "failed":
                    failed_index = pending.get("failed_at_index")
                    if failed_index is not None and idx + 1 > failed_index:
                        rec.pop("applied_hash", None)
                        rec.pop("matched_current_recipe_hash", None)
                        rec["status"] = "batch_failed_before_entry"
                        failures.append(stem)
                    else:
                        _record_current_state(meta, "terminal_result_missing")
                        failures.append(stem)
                        reconciliation.append({"stem": stem, "result": "current_state_checked_after_missing_result"})
                    continue
                _record_current_state(meta, "nested_result_missing")
                reconciliation.append({"stem": stem, "result": "current_state_checked_after_missing_result"})
                continue

            entry = results[idx]
            data = entry.get("data") if isinstance(entry, dict) else None
            if isinstance(data, dict) and (data.get("status") == "conflict" or data.get("applied") is False):
                rec["status"] = "conflict_requires_review"
                rec["conflict_recipe_hash"] = meta["recipe_hash"]
                rec["conflict_request_id"] = request_id
                rec["conflict_at"] = time.time()
                rec["conflict_reason"] = {
                    "status": data.get("status"),
                    "code": data.get("code"),
                    "conflicts": data.get("conflicts"),
                }
                rec.pop("applied_hash", None)
                rec.pop("matched_current_recipe_hash", None)
                rec["readback_mismatches"] = []
                conflicts.append(stem)
                continue
            if not isinstance(entry, dict) or entry.get("ok") is not True or not isinstance(data, dict):
                _record_current_state(meta, "nested_result_invalid")
                reconciliation.append({"stem": stem, "result": "current_state_checked_after_invalid_result"})
                continue
            if data.get("after_pending") is True:
                _record_current_state(meta, "nested_after_pending")
                reconciliation.append({"stem": stem, "result": "current_state_checked_after_after_pending"})
                continue

            try:
                after_snap = client.get_develop_snapshot(vc_uuid)
            except Exception as exc:
                rec.pop("applied_hash", None)
                rec.pop("matched_current_recipe_hash", None)
                rec["needs_review_recipe_hash"] = meta["recipe_hash"]
                rec["needs_review_vc_uuid"] = vc_uuid
                rec["status"] = "needs_review"
                rec["needs_review_snapshot"] = {
                    "reason": "successful_result_readback_error",
                    "request_id": request_id,
                    "error": str(exc),
                    "at": time.time(),
                }
                needs_review.append({"stem": stem, "reason": "successful_result_readback_error", "readback_error": str(exc)})
                continue
            photo_info = after_snap.get("photo") or {}
            after_settings = after_snap.get("settings") or {}
            if not photo_info.get("is_virtual_copy") or photo_info.get("edit_protected") is not False:
                field_mismatches = [{
                    "key": "edit_protected",
                    "requested": False,
                    "actual": photo_info.get("edit_protected"),
                }]
            else:
                field_mismatches = _readback_mismatches(requested, after_settings)
            if field_mismatches:
                rec.pop("applied_hash", None)
                rec.pop("matched_current_recipe_hash", None)
                rec["needs_review_recipe_hash"] = meta["recipe_hash"]
                rec["needs_review_vc_uuid"] = vc_uuid
                rec["status"] = "needs_review"
                rec["readback_mismatches"] = field_mismatches
                mismatches_report.append({"stem": stem, "mismatches": field_mismatches})
                needs_review.append({"stem": stem, "reason": "readback_mismatch", "mismatches": field_mismatches})
                continue

            # A success entry must not carry an explicit rejection, and every requested field
            # must match a fresh Catalog snapshot before this hash is considered applied.
            rec["applied_hash"] = meta["recipe_hash"]
            rec.pop("matched_current_recipe_hash", None)
            rec.pop("needs_review_recipe_hash", None)
            rec.pop("needs_review_vc_uuid", None)
            rec.pop("conflict_recipe_hash", None)
            rec.pop("conflict_request_id", None)
            rec.pop("conflict_at", None)
            rec.pop("conflict_reason", None)
            rec["readback_mismatches"] = []
            rec["applied_at"] = time.time()
            rec["status"] = "applied"
            applied_count += 1

        terminal_status = (
            "interrupted_reconciled" if run_status == "interrupted"
            else "failed_reconciled" if run_status == "failed"
            else "completed_reconciled"
        )
        pending["status"] = terminal_status
        pending["reconciliation"] = reconciliation
        pending["needs_review_stems"] = [item["stem"] for item in needs_review]
        pending["matched_current_stems"] = matched_current
        pending["conflicted_stems"] = conflicts
        pending["failed_stems"] = failures
        pending["finished_at"] = pending.get("finished_at") or time.time()
        state["last_batch"] = pending
        _remove_pending_batch(state, pending)
        _save_state(state_path, state)
        failed_stems_this_run.update(failures)
        conflicts_this_run.update(conflicts)
        if run_status == "failed" or failures:
            return {
                "ok": False,
                "status": "failed_reconciled",
                "request_id": request_id,
                "failed_stems": failures,
                "conflicted_stems": conflicts,
                "needs_review_stems": [item["stem"] for item in needs_review],
                "matched_current_stems": matched_current,
                "mismatches": [item for item in mismatches_report],
                "failed_at_index": pending.get("failed_at_index"),
                "message": pending.get("error"),
                "can_continue": True,
                "state_path": str(state_path),
            }
        if conflicts:
            return {
                "ok": False,
                "status": "conflict",
                "request_id": request_id,
                "conflicted_stems": conflicts,
                "needs_review_stems": [item["stem"] for item in needs_review],
                "matched_current_stems": matched_current,
                "can_continue": True,
                "state_path": str(state_path),
            }
        if needs_review:
            return {
                "ok": False,
                "status": "needs_review",
                "request_id": request_id,
                "needs_review_stems": [item["stem"] for item in needs_review],
                "matched_current_stems": matched_current,
                "message": pending.get("error") or "Current Lightroom settings need review before reapplying this recipe.",
                "can_continue": True,
                "state_path": str(state_path),
            }
        if run_status == "interrupted":
            return {
                "ok": True,
                "status": "interrupted_reconciled",
                "request_id": request_id,
                "matched_current_stems": matched_current,
                "can_continue": True,
                "state_path": str(state_path),
            }
        _record_progress(
            "apply",
            applied_count,
            len(apply_needed),
            force_log=True,
            extra=f"mismatches={len(mismatches_report)}",
        )
        _save_state(state_path, state)
        return {
            "ok": True,
            "status": "applied",
            "request_id": request_id,
            "matched_current_stems": matched_current,
            "can_continue": True,
        }

    inflight_blocked_stems: set[str] = set()
    for pending in list(_pending_batches(state)):
        if pending.get("kind") != "sync":
            params = ((pending.get("payload") or {}).get("params") or {})
            target_vcs = {pending.get("target_vc_uuid")}
            target_vcs.update(
                (item.get("params") or {}).get("photo_uuid")
                for item in params.get("commands", [])
                if isinstance(item, dict)
            )
            live_statuses = {"prepared", "submitting", "submitted", "unknown", "interrupted", "conflict", "failed", "needs_reconciliation"}
            if pending.get("status") in live_statuses:
                inflight_blocked_stems.update(
                    it["stem"] for it in target_items
                    if _resolve_vc(it) in target_vcs
                )
            continue
        pending_stems = {meta.get("stem") for meta in pending.get("entries", []) if meta.get("stem")}
        selected_stems = {it["stem"] for it in target_items}
        if not pending_stems.intersection(selected_stems):
            continue
        same_operation = pending.get("operation_fingerprint") == sync_fingerprint
        if pending.get("status") == "prepared" and not same_operation:
            pending["status"] = "superseded_before_submission"
            state["last_batch"] = pending
            _remove_pending_batch(state, pending)
            _save_state(state_path, state)
            continue
        _check_pending_binding(client, pending)
        outcome = _consume_pending_batch(pending)
        if outcome.get("status") == "failed_reconciled":
            failed_stems_this_run.update(outcome.get("failed_stems") or [])
        if outcome.get("status") == "conflict":
            conflicts_this_run.update(outcome.get("conflicted_stems") or [])
        if outcome.get("status") == "unknown":
            inflight_blocked_stems.update(outcome.get("blocked_stems") or pending_stems)
        if not same_operation and outcome.get("status") == "unknown":
            inflight_blocked_stems.update(pending_stems.intersection(selected_stems))

    # Recalculate after reconciliation, which may have committed verified hashes.
    apply_needed = [it for it in target_items if it["stem"] not in inflight_blocked_stems and _needs_apply(it)]
    export_needed = [it for it in target_items if it["stem"] not in inflight_blocked_stems and _needs_export(it)]
    vc_needed = [it for it in target_items if _resolve_vc(it) is None]
    conflict_blocked_stems = [
        it["stem"] for it in target_items
        if not export_only
        and not force_reapply
        and _is_conflict_blocked(it)
    ]
    if vc_needed:
        stems = [it["stem"] for it in vc_needed]
        return {
            "ok": False,
            "status": "target_required",
            "message": "Select an exact virtual copy UUID with --target-vc STEM=<vc_uuid>; automatic copy creation is disabled.",
            "stems": stems,
            "state_path": str(state_path),
        }

    for start in range(0, len(apply_needed), batch_size):
        chunk = [
            it for it in apply_needed[start:start + batch_size]
            if it["stem"] not in inflight_blocked_stems
        ]
        batch_cmds: list[dict] = []
        chunk_meta: list[dict] = []

        for it in chunk:
            vc_uuid = _resolve_vc(it)
            if not vc_uuid:
                raise LrOpsError(f"Missing vc_uuid for {it['stem']} during apply phase")
            snap = client.get_develop_snapshot(vc_uuid)
            photo_info = snap.get("photo") or {}
            before_settings = snap.get("settings") or {}
            if not photo_info.get("is_virtual_copy"):
                raise LrOpsError(f"Refusing to modify master photo {vc_uuid} ({it['stem']})")
            copy_name = photo_info.get("copy_name") or ""
            if photo_info.get("edit_protected") is True:
                skipped_protected.append(it["stem"])
                rec = state_items.setdefault(it["stem"], {"master_uuid": it["master_uuid"], "vc_uuid": vc_uuid})
                rec["status"] = "skipped_protected"
                _save_state(state_path, state)
                continue
            if photo_info.get("edit_protected") is not False:
                raise LrOpsError(f"Protection state is missing for virtual copy {vc_uuid} ({it['stem']}); refusing to write.")

            effective_settings = dict(it["settings"])
            if it.get("crop_spec"):
                dims = it.get("dimensions_hint") or [0, 0]
                disp_w = photo_info.get("width") or dims[0]
                disp_h = photo_info.get("height") or dims[1]
                lr_ori = before_settings.get("orientation") or it.get("orientation_hint") or "AB"
                effective_settings.update(
                    compute_lr_crop(it["crop_spec"], disp_width=disp_w, disp_height=disp_h, lr_orientation=lr_ori)
                )

            validate_wb_patch(effective_settings, before_settings)
            if not client.catalog_identity or not client.access_mode:
                raise LrOpsError("Cannot apply sync without a probed Catalog identity and access mode")
            batch_cmds.append({
                "command": "apply_candidate",
                "params": {
                    "photo_uuid": vc_uuid,
                    "settings": effective_settings,
                    "request_id": str(uuid.uuid4()),
                    "expected_catalog_identity": client.catalog_identity,
                    "expected_access_mode": client.access_mode,
                    "require_in_place_guard": True,
                    "field_guard_v1": True,
                    "expected_settings_snapshot": before_settings,
                },
            })
            chunk_meta.append({
                "stem": it["stem"],
                "master_uuid": it["master_uuid"],
                "vc_uuid": vc_uuid,
                "recipe_hash": it["recipe_hash"],
                "settings": effective_settings,
                "copy_name": copy_name,
            })

        if not batch_cmds:
            continue

        payload = client.make_batch_payload(batch_cmds, str(uuid.uuid4()))
        pending = {
            "kind": "sync",
            "request_id": payload["params"]["request_id"],
            "payload": payload,
            "status": "prepared",
            "entries": chunk_meta,
            "operation_fingerprint": sync_fingerprint,
            "created_at": time.time(),
        }
        for meta in chunk_meta:
            rec = state_items.setdefault(meta["stem"], {"master_uuid": meta["master_uuid"], "vc_uuid": meta["vc_uuid"]})
            rec["vc_uuid"] = meta["vc_uuid"]
            rec["target_selected_explicitly"] = True
            rec.pop("applied_hash", None)
            rec["status"] = "pending_batch"
        _append_pending_batch(state, pending)
        _save_state(state_path, state)

        outcome = _consume_pending_batch(pending)
        if outcome.get("status") == "failed_reconciled":
            failed_stems_this_run.update(outcome.get("failed_stems") or [])
        if outcome.get("status") == "conflict":
            conflicts_this_run.update(outcome.get("conflicted_stems") or [])
        if outcome.get("status") == "unknown":
            inflight_blocked_stems.update(outcome.get("blocked_stems") or (meta["stem"] for meta in chunk_meta))

    # Phase 3: Serial atomic export. One failed item must not abort the rest;
    # the caller receives the structured partial result and can retry only the
    # failed/unverified stems.
    exported_count = 0
    if not apply_only and output_dir is not None:
        output_dir = Path(output_dir)
        export_total = len([it for it in export_needed if it["stem"] not in failed_stems_this_run])
        for it in target_items:
            if (
                it["stem"] in skipped_protected
                or it["stem"] in inflight_blocked_stems
                or it["stem"] in failed_stems_this_run
            ):
                continue
            if not _needs_export(it):
                continue
            vc_uuid = _resolve_vc(it)
            if not vc_uuid:
                raise LrOpsError(f"Cannot export {it['stem']}: no vc_uuid resolved")
            dest = output_dir / f"{it['stem']}.jpg"
            rec = state_items.setdefault(it["stem"], {"master_uuid": it["master_uuid"], "vc_uuid": vc_uuid})
            rec["target_selected_explicitly"] = True
            rec["vc_uuid"] = vc_uuid
            existing_job_id = (
                rec.get("export_job_id")
                if isinstance(rec.get("export_job_id"), str)
                else None
            )
            resume_job_id = None
            if (
                not force_reexport
                and existing_job_id is not None
                and rec.get("export_job_recipe_hash") == it["recipe_hash"]
                and rec.get("export_spec_hash") == export_spec_hash
                and rec.get("export_job_vc_uuid") == vc_uuid
            ):
                resume_job_id = existing_job_id

            def _record_abandoned_export_job(job_id, reason, *, rec=rec, it=it) -> None:
                """Keep the old job auditable when its ID is cleared or ignored."""
                evidence = {
                    "job_id": job_id,
                    "recipe_hash": rec.get("export_job_recipe_hash") or it["recipe_hash"],
                    "export_spec_hash": rec.get("export_spec_hash") or export_spec_hash,
                    "vc_uuid": rec.get("export_job_vc_uuid") or rec.get("vc_uuid"),
                    "job_status": getattr(reason, "job_status", None),
                    "reason": str(reason),
                    "abandoned_at": time.time(),
                }
                rec.setdefault("export_abandoned_jobs", []).append(evidence)
                if rec.get("export_job_id") == job_id:
                    for key in (
                        "export_job_id", "export_job_recipe_hash", "export_spec_hash",
                        "export_job_vc_uuid", "export_job_status", "export_job_submitted_at",
                    ):
                        rec.pop(key, None)
                _save_state(state_path, state)

            if existing_job_id is not None and existing_job_id != resume_job_id:
                _record_abandoned_export_job(
                    existing_job_id,
                    "force_reexport" if force_reexport else "superseded_before_resume",
                )

            def _persist_export_job(job_id: str, *, rec=rec, it=it, vc_uuid=vc_uuid) -> None:
                # Persist acceptance before polling so a later crash or lost
                # reply resumes this exact job instead of exporting again.
                rec["export_job_id"] = job_id
                rec["export_job_recipe_hash"] = it["recipe_hash"]
                rec["export_spec_hash"] = export_spec_hash
                rec["export_job_vc_uuid"] = vc_uuid
                rec["export_job_status"] = "submitted"
                rec["export_job_submitted_at"] = time.time()
                rec.pop("exported_hash", None)
                rec.pop("exported_at", None)
                _save_state(state_path, state)

            try:
                exp_info = _export_atomic(
                    client, vc_uuid, dest,
                    max_edge=max_edge,
                    reencode_quality=reencode_quality,
                    max_file_kb=max_file_kb,
                    min_quality=min_quality,
                    keep_resolution=keep_resolution,
                    resume_job_id=resume_job_id,
                    on_job_id=_persist_export_job,
                    on_job_abandoned=_record_abandoned_export_job,
                )
            except Exception as exc:
                rec.pop("exported_hash", None)
                rec.pop("exported_at", None)
                rec["status"] = "export_failed"
                rec["export_error"] = str(exc)
                rec["export_failed_at"] = time.time()
                export_errors[it["stem"]] = {
                    "type": type(exc).__name__,
                    "job_id": getattr(exc, "job_id", None) or rec.get("export_job_id"),
                    "job_status": getattr(exc, "job_status", None),
                    "message": str(exc),
                }
                export_failed_stems.add(it["stem"])
                _save_state(state_path, state)
                _record_progress(
                    "export",
                    exported_count,
                    max(export_total, exported_count),
                    force_log=True,
                    extra=f"failed={it['stem']}",
                )
                continue
            for key in (
                "export_job_id", "export_job_recipe_hash", "export_spec_hash",
                "export_job_vc_uuid", "export_job_status", "export_job_submitted_at",
                "export_error", "export_failed_at",
            ):
                rec.pop(key, None)
            if rec.get("status") == "export_failed":
                rec["status"] = (
                    "applied" if rec.get("applied_hash") == it["recipe_hash"]
                    else "matched_current" if rec.get("matched_current_recipe_hash") == it["recipe_hash"]
                    else "exported"
                )
            rec["exported_hash"] = it["recipe_hash"]
            rec["export_spec_hash"] = export_spec_hash
            rec["export"] = exp_info
            rec["exported_at"] = time.time()
            exported_count += 1
            _record_progress(
                "export",
                exported_count,
                export_total,
                force_log=(exported_count == 1 or exported_count % 10 == 0 or exported_count == export_total),
                extra=f"last={it['stem']} ({exp_info.get('kb')} KB, q={exp_info.get('quality_used')})",
            )
            _save_state(state_path, state)

    _record_progress("done", len(target_items), len(target_items), force_log=False)
    _save_state(state_path, state)

    conflict_blocked_stems = [it["stem"] for it in target_items if _is_conflict_blocked(it)]
    needs_review_stems = [it["stem"] for it in target_items if _is_needs_review_blocked(it)]
    unverified_export_stems = sorted(
        it["stem"] for it in target_items
        if (export_only or force_reexport)
        and (_is_write_blocked(it) or not _has_verified_recipe_state(it))
    )
    matched_current_stems = [
        it["stem"] for it in target_items
        if state_items.get(it["stem"], {}).get("matched_current_recipe_hash") == it["recipe_hash"]
    ]
    return {
        "ok": not (
            conflict_blocked_stems or needs_review_stems or inflight_blocked_stems
            or failed_stems_this_run or export_failed_stems or conflicts_this_run
            or unverified_export_stems or skipped_protected
        ),
        "dry_run": False,
        "target_count": len(target_items),
        "applied_count": applied_count,
        "exported_count": exported_count,
        "skipped_protected": skipped_protected,
        "conflict_blocked_stems": conflict_blocked_stems,
        "needs_review_stems": needs_review_stems,
        "unverified_export_stems": unverified_export_stems,
        "matched_current_stems": matched_current_stems,
        "pending_stems": sorted(inflight_blocked_stems),
        "failed_stems": sorted(failed_stems_this_run | export_failed_stems),
        "export_failed_stems": sorted(export_failed_stems),
        "export_errors": export_errors,
        "status": (
            "unknown" if inflight_blocked_stems
            else "failed_reconciled" if failed_stems_this_run
            else "conflict" if conflicts_this_run
            else "conflict_blocked" if conflict_blocked_stems
            else "needs_review" if needs_review_stems or unverified_export_stems
            else "partial" if skipped_protected or export_failed_stems
            else "completed"
        ),
        "mismatches_count": len(mismatches_report),
        "mismatches": mismatches_report[:20],
        "state_path": str(state_path),
    }
