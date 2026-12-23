"""Optional native-mask review. LR renders effects, geometry is only a sketch."""
import io
import math

import numpy as np
from PIL import Image

VIEWS = ("mask", "overlay", "effect", "compare", "all")


def coverage(group, size):
    """Approximate TRLR shapes in uncropped coordinates. Never decode AI by guessing."""
    w, h = size
    x = (np.arange(w, dtype=np.float32)[None, :] + .5) / w
    y = (np.arange(h, dtype=np.float32)[:, None] + .5) / h
    remaining = 4096
    pixels = 80_000_000

    def paint(c):
        nonlocal remaining, pixels
        r = float(c["Radius"]) * min(w, h)
        hard = float(c["CenterWeight"])
        flow = float(c["Flow"])
        if not (0 < r <= max(w, h) and 0 <= hard <= 1 and 0 <= flow <= 1):
            raise ValueError("unsupported brush")
        a = np.zeros((h, w), dtype=np.float32)
        count = 0
        for dab in c["Dabs"]:
            parts = dab.split()
            if len(parts) == 2 and parts[0] == "f":
                flow = float(parts[1])
                if not 0 <= flow <= 1:
                    raise ValueError("unsupported flow")
                continue
            if len(parts) != 3 or parts[0] != "d":
                raise ValueError("unsupported dab encoding")
            remaining -= 1
            count += 1
            cx, cy = float(parts[1]) * w, float(parts[2]) * h
            i, j = max(0, math.floor(cx-r)), max(0, math.floor(cy-r))
            k, l = min(w, math.ceil(cx+r)), min(h, math.ceil(cy+r))
            if remaining < 0 or not (0 <= cx <= w and 0 <= cy <= h):
                raise ValueError("unsupported brush path")
            pixels -= (k-i)*(l-j)
            if pixels < 0:
                raise ValueError("brush too large for this preview, reduce preview_max_edge")
            d = np.hypot(x[:, i:k]*w-cx, y[j:l]*h-cy) / r
            patch = a[j:l, i:k]
            np.maximum(patch, np.clip((1-d)/max(.00001, 1-hard), 0, 1)*flow, out=patch)
        if not count:
            raise ValueError("empty brush")
        return a

    def render(parts, depth=0):
        if depth > 4 or not parts or len(parts) > 128:
            raise ValueError("unsupported component tree")
        out = np.zeros((h, w), dtype=np.float32)
        for c in parts:
            if c.get("MaskActive") is False:
                continue
            if c.get("ErrorReason") or c.get("MaskBlendMode", 0) not in (0, 1):
                raise ValueError("invalid or unsupported component")
            kind = c["What"]
            if kind == "Mask/Gradient":
                dx, dy = (c["FullX"]-c["ZeroX"])*w, (c["FullY"]-c["ZeroY"])*h
                if not dx and not dy:
                    raise ValueError("degenerate gradient")
                a = np.clip(((x-c["ZeroX"])*w*dx+(y-c["ZeroY"])*h*dy)/(dx*dx+dy*dy), 0, 1)
            elif kind == "Mask/CircularGradient":
                rx, ry = (c["Right"]-c["Left"])/2, (c["Bottom"]-c["Top"])/2
                if min(rx, ry) <= 0:
                    raise ValueError("degenerate radial")
                dx, dy = (x-c["Left"]-rx)*w, (y-c["Top"]-ry)*h
                angle = math.radians(c.get("Angle", 0))
                co, si = math.cos(angle), math.sin(angle)
                d = np.hypot((co*dx+si*dy)/(rx*w), (co*dy-si*dx)/(ry*h))
                a = np.clip((1-d)/max(.00001, c["Feather"]/100), 0, 1)
            elif kind == "Mask/Paint":
                a = paint(c)
            elif kind == "Mask/Aggregate":
                a = render(c["Masks"], depth+1)
            else:
                raise ValueError("native overlay required for AI or unsupported masks")
            if c.get("MaskInverted"):
                a = 1-a
            if c.get("MaskBlendMode") == 1:
                out *= 1-a
            else:
                np.maximum(out, a, out=out)
        return out

    alpha = render(group["CorrectionMasks"])
    if group.get("CorrectionInverted"):
        alpha = 1-alpha
    if not np.isfinite(alpha).all():
        raise ValueError("non-finite geometry")
    return Image.fromarray(np.rint(alpha*255).astype("uint8"))


def selected(settings, key):
    matches = [g for g in settings.get("MaskGroupBasedCorrections", [])
               if g.get("CorrectionSyncID") == key]
    if not key or len(matches) != 1:
        raise ValueError("Select one existing correction_id from inspect")
    return matches[0]


def unrelated(settings, key):
    other = {k:v for k,v in settings.items() if k not in ("UUID", "HasSettings")}
    other["MaskGroupBasedCorrections"] = [
        g for g in settings.get("MaskGroupBasedCorrections", []) if g.get("CorrectionSyncID") != key]
    return other


def snapshot(client, photo):
    snap = client.run("get_develop_snapshot", {"photo_uuid": photo})
    if snap["photo"]["uuid"] != photo or not isinstance(snap["settings"], dict):
        raise ValueError("Unexpected review target")
    return snap


def frame(client, media, snap, edge):
    photo = snap["photo"]["uuid"]
    job = client.run("export_preview", {"photo_uuid": photo, "long_edge": max(64, edge)})
    raw = media._read_export(client.fetch_output, job)
    if snapshot(client, photo) != snap:
        raise ValueError("Photo changed during review. Inspect again.")
    with Image.open(io.BytesIO(raw)) as image:
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        return image.convert("RGB")


def component_settings(component, depth=0):
    """Keep brush parameters but never send thousands of dabs with a review."""
    keys = ("What", "MaskName", "MaskSyncID", "MaskActive", "MaskInverted",
            "MaskBlendMode", "MaskValue", "Radius", "Flow", "CenterWeight",
            "FullX", "FullY", "ZeroX", "ZeroY", "Left", "Top", "Right", "Bottom",
            "Angle", "Feather", "Roundness", "Midpoint", "Flipped", "ErrorReason")
    result = {k:component[k] for k in keys if k in component}
    if component.get("Dabs"):
        result["dab_count"] = sum(str(d).startswith("d ") for d in component["Dabs"])
    if component.get("Masks") and depth < 4:
        result["children"] = [component_settings(c, depth+1) for c in component["Masks"][:16]]
    return result


def review(client, media, snap, key, view, edge, prior=None, prior_kind=None):
    settings = snap["settings"]
    group = selected(settings, key)
    meta = {"correction_id":key, "coverage_verified":False, "name":group.get("CorrectionName"),
            "components":[component_settings(c) for c in group.get("CorrectionMasks", [])],
            "active":group.get("CorrectionActive", True), "amount":group.get("CorrectionAmount", 1),
            "local":{k:v for k,v in group.items() if k.startswith("Local") and type(v) in (float,int)}}
    images = []
    current = frame(client, media, snap, edge) if view != "mask" else None
    if view in ("mask", "overlay", "all"):
        try:
            info = snap["photo"]
            w, h = info["width"], info["height"]
            if min(w,h) <= 0:
                raise ValueError("missing native dimensions")
            s = min(1, edge/max(w,h))
            mask = coverage(group, (max(1,round(w*s)), max(1,round(h*s))))
            meta["coverage"] = "estimated_uncropped_geometry_not_Lightroom_alpha"
            if view in ("mask","all"):
                images.append(("estimated_mask", mask))
            if view in ("overlay","all"):
                crop = [settings.get(k,d) for k,d in zip(
                    ("CropLeft","CropTop","CropRight","CropBottom"), (0,0,1,1))]
                if (settings.get("CropAngle",0) or settings.get("Orientation","AB") not in ("AB",1)
                        or crop != [0,0,1,1] or abs(current.width*h/current.height/w-1) > .01):
                    raise ValueError("overlay unavailable for transformed or cropped render")
                alpha = mask.resize(current.size).point(lambda v: v*.5)
                images.append(("estimated_overlay", Image.composite(
                    Image.new("RGB", current.size, (255,30,60)), current, alpha)))
                meta["alignment_verified"] = False
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            meta["coverage_note"] = str(exc) + ". Check Lightroom White on Black."
    if view in ("all","compare"):
        if prior is not None and prior.size == current.size:
            images.append((prior_kind, prior))
        else:
            meta["comparison_unavailable"] = "Need matching off_uuid or a verified pre-edit render."
    if view in ("effect","compare","all"):
        images.append(("current_lr", current))
    meta["images"] = [label for label,_ in images]
    meta["dimensions"] = [list(image.size) for _, image in images]
    return meta, [image for _,image in images]


def off_frame(client, media, target, key, other_uuid, edge):
    other = snapshot(client, other_uuid)
    master = target["photo"].get("master_uuid")
    if not master or master != other["photo"].get("master_uuid"):
        raise ValueError("Comparison requires the same master")
    a, b = target["settings"], other["settings"]
    if unrelated(a, key) != unrelated(b, key):
        raise ValueError("Other develop settings or masks differ")
    if selected(a, key).get("CorrectionActive") is False:
        raise ValueError("Target mask is already disabled")
    if any(g.get("CorrectionSyncID") == key and g.get("CorrectionActive", True)
           for g in b.get("MaskGroupBasedCorrections", [])):
        raise ValueError("Reference mask is still enabled")
    return frame(client, media, other, edge)


def execute(wb, media, params, view, off_uuid, edge):
    from lr_ops.native_mask import validate_request
    validate_request(params)
    action = params.get("action", "inspect")
    photo = params["photo_uuid"]
    key = params.get("correction_id")
    if view not in VIEWS or action == "recompute" or (action == "inspect" and not key):
        raise ValueError("Review requires inspect + correction_id, create or update")
    if off_uuid is not None and (action != "inspect" or view not in ("all", "compare")
                                 or not isinstance(off_uuid, str) or not 1 <= len(off_uuid) <= 256
                                 or off_uuid == photo):
        raise ValueError("off_uuid needs a distinct reference for inspect compare/all")
    client = wb.catalog_client()
    prior = None
    label = "before_edit_lr"
    if action != "inspect" and view in ("all", "compare"):
        before = snapshot(client, photo)
        if not before["photo"].get("is_virtual_copy") or before["photo"].get("edit_protected"):
            raise ValueError("Review edits require an editable virtual copy")
        prior = frame(client, media, before, edge)
    # Keep the regular capability, copy, request-id and token checks for writes.
    if action == "inspect":
        result = client.run("native_mask", params)
    else:
        result = wb.native_mask(**params)
    if action != "inspect" and result.get("catalog_applied") is not True:
        return result, {"unavailable":"Write not verified. Do not replay."}, []
    try:
        key = result.get("correction_id") or key
        snap = snapshot(client, photo)
        check = client.run("native_mask", {"action":"inspect", "photo_uuid":photo})
        if not check.get("expected_token") or check["expected_token"] != result.get("expected_token"):
            raise ValueError("Mask changed, inspect again")
        if off_uuid:
            prior = off_frame(client, media, snap, key, off_uuid, edge)
            label = "mask_off_lr"
        elif prior is not None:
            if (before["settings"] != result.get("before_settings")
                    or snap["settings"] != result.get("after_settings")
                    or unrelated(before["settings"],key) != unrelated(snap["settings"],key)):
                prior = None
        data, images = review(client, media, snap, key, view, edge, prior, label)
        return result, data, images
    except Exception as exc:
        # A failed optional preview cannot turn a completed edit into a retry.
        return result, {"unavailable":str(exc)[:320],"retry":"inspect only"}, []
