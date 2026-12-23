"""Independent image export and deterministic measurement adapters."""
from __future__ import annotations

import os
import hashlib
import re
import builtins
import io
import json
import tempfile
import subprocess
import sys
from pathlib import Path, PureWindowsPath

from PIL import Image
from workbench.artifacts import build_artifact_ref
from workbench.image_tools import decode_srgb, measure_image
from workbench.color_patches import (compare_region_signatures,
                                     digital_references, measure_patches,
                                     region_overlay)
from workbench.lrops import (JobPending, JobSubmissionUnknown, LrOpsError,
                            OutputTransferUnavailable, ProbeUnavailable, QueueBackpressure)
from workbench.srgb_profile import SRGB_ICC
from workbench.state import StoreError

from .local_media import publish_image

EXPORT_FORMATS = ("jpeg",)
EXPORT_EDGE_LADDER = (2048, 1024, 512)
ANALYSIS_MAX_EDGE = 1024


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _check_edge(value, lo=64, hi=4096, name="max_edge"):
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{name} must be an integer from {lo} to {hi}")
    return value


def _windows_photoshop():
    """Only use the machine-registered Photoshop app, never PATH or a shell."""
    import winreg
    key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Photoshop.exe"
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_READ | view) as handle:
                raw, kind = winreg.QueryValueEx(handle, None)
            if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(raw, str):
                continue
            if kind == winreg.REG_EXPAND_SZ:
                raw = winreg.ExpandEnvironmentStrings(raw)
            exe = PureWindowsPath(raw.strip().strip('"'))
            if (exe.is_absolute() and re.fullmatch("[a-zA-Z]:", exe.drive)
                    and exe.name.lower() == "photoshop.exe" and Path(exe).is_file()):
                return str(exe)
        except OSError:
            continue
    return None


def detected_editors() -> list[str]:
    """Best-effort inventory on the MCP host. No launches or permission inference."""
    found = set()
    if sys.platform == "darwin":
        for root in (Path("/Applications"), Path.home() / "Applications"):
            for name, patterns in {
                "Photoshop": ("Adobe Photoshop*.app", "Adobe Photoshop*/Adobe Photoshop*.app"),
                "PhotoCraft": ("PhotoCraft.app",),
            }.items():
                if any((bundle / "Contents/Info.plist").is_file()
                       for pat in patterns for bundle in root.glob(pat)):
                    found.add(name)
    elif sys.platform == "win32":
        if _windows_photoshop():
            found.add("Photoshop")
        for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            folder = os.environ.get(key)
            if folder and any((Path(folder) / sub / "PhotoCraft/PhotoCraft.exe").is_file()
                              for sub in ("", "Programs")):
                found.add("PhotoCraft")
    return sorted(found)


def _open_photoshop(path: Path) -> str:
    """Request a native file open without assuming a Photoshop release year."""
    if sys.platform == "win32":
        exe = _windows_photoshop()
        if not exe:
            return "manual_open_required"
        try:
            subprocess.Popen([exe, str(path.resolve())], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return "open_failed"
        return "open_requested"
    if sys.platform != "darwin":
        return "manual_open_required"
    try:
        result = subprocess.run(
            ["/usr/bin/open", "-b", "com.adobe.Photoshop", str(path.resolve())],
            capture_output=True, timeout=15, check=False)
    except subprocess.TimeoutExpired:
        return "open_unknown"
    except OSError:
        return "open_failed"
    return "open_requested" if result.returncode == 0 else "open_failed"


class MediaTools:
    def __init__(self, wb):
        self.wb = wb

    @staticmethod
    def _read_export(fetch, data, job_id=None):
        ref = data.get('output_ref')
        if not ref:
            raise LrOpsError('导出未返回文件句柄')
        with tempfile.TemporaryDirectory(prefix='trlr-export-') as directory:
            destination = Path(directory) / 'preview.jpg'
            try:
                fetch(ref, destination)
            except OutputTransferUnavailable as exc:
                raise JobPending('export_preview', job_id or ref, 'output_unavailable') from exc
            content = destination.read_bytes()
        if not content:
            raise LrOpsError(f'Export job {job_id or ref} returned an empty file')
        return content

    def _live_export(self, photo_uuid: str, max_edge: int | None, resume_job_id=None) -> tuple[bytes, int, list]:
        """按重试阶梯渲染导出；返回 (字节, 实际 edge, 尝试记录)。

        max_edge=None 表示全尺寸导出（long_edge=0，Lightroom 端不做尺寸约束）。
        """
        client = self.wb.catalog_client()
        if resume_job_id is not None:
            job = client.export_job(resume_job_id, photo_uuid)
            if job['params'].get('handoff'):
                raise ValueError('Resume with the original handoff preset')
            status = job['status']
            if status not in ('done', 'failed'):
                raise JobPending('export_preview', resume_job_id, status)
            result = job.get('result') or {}
            if not result.get('ok'):
                raise LrOpsError(f'Export job {resume_job_id} failed: {result.get("error")}')
            edge = job['params'].get('long_edge', 0)
            return self._read_export(client.client.fetch_output, result['data'], resume_job_id), edge, []
        ladder = [0 if max_edge is None else max_edge]
        for fallback in EXPORT_EDGE_LADDER:
            if ladder[-1] == 0 or fallback < ladder[-1]:
                ladder.append(fallback)
        attempts = []
        for edge in ladder:
            try:
                data = client.run("export_preview", {"photo_uuid": photo_uuid, "long_edge": edge})
            except (JobPending, JobSubmissionUnknown, ProbeUnavailable, QueueBackpressure):
                raise
            except LrOpsError as exc:
                if not any(marker in str(exc).lower() for marker in (
                        'export_preview: render_failed', 'expected file is missing')):
                    raise
                attempts.append({"edge": edge, "ok": False, "error": str(exc)})
            else:
                content = self._read_export(client.fetch_output, data)
                attempts.append({"edge": edge, "ok": True})
                return content, edge, attempts
        raise LrOpsError("导出在全部重试阶梯上失败: "
                         + json.dumps(attempts, ensure_ascii=False))

    def pixel_crop(self, photo_uuid, box):
        if (not isinstance(box, list) or len(box) != 4
                or any(type(v) is not int or v < 0 for v in box)
                or not 1 <= min(box[2:]) <= max(box[2:]) <= 4096):
            raise ValueError("pixel_crop needs [x,y,width,height], sides 1..4096")
        client = self.wb.catalog_client()
        data = client.run("export_preview", {"photo_uuid": photo_uuid, "long_edge": 0})
        if data.get("long_edge") != 0 or (data.get("photo") or {}).get("uuid") != photo_uuid:
            raise LrOpsError("Cannot confirm full-size crop source")
        payload = self._read_export(client.fetch_output, data)
        x, y, w, h = box
        with Image.open(io.BytesIO(payload)) as image:
            if image.format != "JPEG" or x+w > image.width or y+h > image.height:
                raise ValueError(f"Expected JPEG crop within {image.size}")
            buf = io.BytesIO()
            image.crop((x, y, x+w, y+h)).save(buf, "PNG")
            return buf.getvalue(), {"photo_uuid": photo_uuid, "pixel_crop": box,
                "source_dimensions": list(image.size), "source": "full_render_jpeg",
                "source_sha256": _sha256(payload)}

    def _reopen(self, key, photo_uuid, handoff, open_in_photoshop):
        if not isinstance(key, str) or not re.fullmatch(r"handoff-[a-z0-9_]{8}", key):
            raise ValueError("Invalid reopen_id")
        folder = self.wb.store.root / "exports" / key
        receipt = folder / "receipt.json"
        if folder.is_symlink() or receipt.is_symlink() or not receipt.is_file():
            raise ValueError("Missing handoff receipt")
        record = json.loads(receipt.read_text(encoding="utf8"))
        if record["photo_uuid"] != photo_uuid or record["handoff"] != handoff:
            raise ValueError("Wrong handoff or photo_uuid")
        if record.get("catalog_identity") != self.wb.catalog_client().catalog_identity:
            raise ValueError("Handoff belongs to another or unidentified Catalog")
        digest = record["sha256"]
        if not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("Invalid receipt digest")
        dest = folder / ("photo-" + digest[:16] + (".tif" if handoff == "tiff16" else ".jpg"))
        if dest.is_symlink() or not dest.is_file() or _sha256(dest.read_bytes()) != digest:
            raise ValueError("Handoff missing or changed, refusing to open")
        return {**record, "export_path": str(dest), "editor_status": _open_photoshop(dest) if open_in_photoshop else "file_only"}

    def external_export(self, photo_uuid, handoff, open_in_photoshop=False,
                        resume_job_id=None, reopen_id=None) -> dict:
        """Keep the exact rendered file, independent of the optional editor launch."""
        if not isinstance(photo_uuid, str) or not photo_uuid.strip():
            raise ValueError("photo_uuid must be a nonempty string")
        if handoff not in ("jpeg100", "tiff16") or type(open_in_photoshop) is not bool:
            raise ValueError("expected jpeg100 or tiff16 and a boolean open_in_photoshop")
        if reopen_id is not None:
            if resume_job_id is not None:
                raise ValueError("reopen_id cannot be combined with resume_job_id")
            return self._reopen(reopen_id, photo_uuid, handoff, open_in_photoshop)
        client = self.wb.catalog_client()
        if resume_job_id is None:
            data = client.run("export_preview", {
                "photo_uuid": photo_uuid, "long_edge": 0, "handoff": handoff})
            fetch = client.fetch_output
        else:
            job = client.export_job(resume_job_id, photo_uuid)
            if job["params"].get("handoff") != handoff or job["params"].get("long_edge") != 0:
                raise ValueError("Export job does not match the full-resolution handoff")
            if job["status"] not in ("done", "failed"):
                raise JobPending("export_preview", resume_job_id, job["status"])
            result = job.get("result") or {}
            if not result.get("ok"):
                raise LrOpsError(f"Export job {resume_job_id} failed: {result.get('error')}")
            data, fetch = result["data"], client.client.fetch_output
        if (data.get("handoff") != handoff or data.get("long_edge") != 0
                or (data.get("photo") or {}).get("uuid") != photo_uuid
                or data.get("color_space") != "sRGB"):
            raise LrOpsError("Unconfirmed handoff: check source UUID, format and Lightroom plugin version")
        payload = self._read_export(fetch, data, resume_job_id)
        tiff = handoff == "tiff16"
        with Image.open(io.BytesIO(payload)) as image:
            if image.format != ("TIFF" if tiff else "JPEG") or image.mode != "RGB":
                raise LrOpsError("Unexpected Lightroom output format")
            if tiff and image.tag_v2.get(258) != (16, 16, 16):
                raise LrOpsError("Lightroom did not deliver a 16-bit RGB TIFF")
            dimensions = list(image.size)
            has_icc = bool(image.info.get("icc_profile"))
            image.load()
        digest = _sha256(payload)
        extension = "tif" if tiff else "jpg"
        directory = self.wb.store.root / "exports"
        directory.mkdir(parents=True, exist_ok=True)
        # Never replace a file the user may already be editing in Photoshop.
        dest = Path(tempfile.mkdtemp(prefix="handoff-", dir=directory)) / f"photo-{digest[:16]}.{extension}"
        publish_image(dest, payload)
        catalog = client.catalog_identity if resume_job_id is None else job["params"]["expected_catalog_identity"]
        record = {"catalog_identity": catalog, "photo_uuid": photo_uuid, "handoff": handoff, "job_id": data["output_ref"],
                "dimensions": dimensions, "bit_depth": 16 if tiff else 8,
                "icc_embedded": has_icc, "requested_color_space": "sRGB",
                "format": "tiff" if tiff else "jpeg", "bytes": len(payload),
                "sha256": digest, "export_path": str(dest),
                "reopen_id": dest.parent.name}
        (dest.parent / "receipt.json").write_text(json.dumps(record), encoding="utf8")
        return {**record, "editor_status": _open_photoshop(dest) if open_in_photoshop else "file_only"}

    def export_image(self, photo_uuid,
                     max_edge=None, format="jpeg", quality=90, resume_job_id=None) -> dict:
        """渲染并保存 JPEG，返回尺寸、文件路径、哈希和 artifact_ref。"""
        # 桥的 live 导出只产 JPEG；不提供把有损源重编码成 PNG 的选项。
        if max_edge is not None:
            _check_edge(max_edge, hi=16384)
        if format not in EXPORT_FORMATS:
            raise ValueError(f"format must be one of {EXPORT_FORMATS}")
        if type(quality) is not int or not 1 <= quality <= 100:
            raise ValueError("quality must be an integer from 1 to 100")
        if not isinstance(photo_uuid, str) or not photo_uuid:
            raise ValueError("photo_uuid must be a nonempty string")
        target_uuid = photo_uuid
        content, actual_edge, attempts = self._live_export(target_uuid, max_edge, resume_job_id)
        basis = "resumed_export" if resume_job_id is not None else "live_export"

        image = Image.open(io.BytesIO(content)).convert("RGB")
        if max_edge is not None and max(image.size) > max_edge:
            scale = max_edge / max(image.size)
            image = image.resize((max(1, builtins.round(image.width * scale)),
                                  max(1, builtins.round(image.height * scale))), Image.LANCZOS)
        out = io.BytesIO()
        image.save(out, format="JPEG", quality=quality, icc_profile=SRGB_ICC)
        ext = "jpg"
        payload = out.getvalue()
        digest = _sha256(payload)

        export_dir = self.wb.store.root / "exports"
        prefix = "photo"
        export_dir.mkdir(parents=True, exist_ok=True)
        final = export_dir / f"{prefix}-{digest[:16]}.{ext}"
        publish_image(final, payload)

        source = {"kind": "photo_export", "photo_uuid": target_uuid}
        artifact = build_artifact_ref(
            final, artifact_id=f"photo:{target_uuid}:export:{digest[:16]}",
            source=source, purpose="verified",
            method="LrExportSession",
            freshness="verified",
            evidence_status="verified_render",
            color_space="sRGB")
        result = {
            "basis": basis,
            "requested_max_edge": max_edge,
            "actual_edge": (actual_edge if actual_edge else max(image.size)),
            "dimensions": [image.width, image.height],
            "format": format,
            "quality": quality,
            "bytes": len(payload),
            "sha256": digest,
            "export_path": str(final),
            "artifact_ref": artifact,
        }
        result["photo_uuid"] = target_uuid
        if len(attempts) > 1 or any(not a["ok"] for a in attempts):
            result["attempts"] = attempts
            result["note"] = ("大图导出失败后已自动降 edge 重试成功，"
                              "实际 edge 见 actual_edge")
        return result

    # ---- 统一图像测量 ----------------------------------------------------------

    @staticmethod
    def _validate_source_keys(source: dict, required: set[str], optional=None):
        optional = optional or set()
        allowed = required | optional
        missing = required - set(source)
        extras = set(source) - allowed
        if missing or extras:
            details = []
            if missing:
                details.append("missing " + ", ".join(sorted(missing)))
            if extras:
                details.append("unexpected " + ", ".join(sorted(extras)))
            raise ValueError("invalid image source: " + "; ".join(details))

    @staticmethod
    def _open_rgb(path_or_bytes, analysis_edge=None):
        return decode_srgb(path_or_bytes, analysis_edge=analysis_edge)

    def _source_image(self, source, *, catalog_edge=2048, analysis_edge=None):
        """Resolve exactly one supported address into an RGB image and provenance."""
        if not isinstance(source, dict) or not source:
            raise ValueError("source must be a nonempty object")
        selectors = [key for key in ("photo_uuid", "root", "episode_id")
                     if key in source]
        if len(selectors) != 1:
            raise ValueError("source must use exactly one address type: photo_uuid, "
                             "root, or episode_id")

        selector = selectors[0]
        if selector == "photo_uuid":
            self._validate_source_keys(source, {"photo_uuid"})
            photo_uuid = source["photo_uuid"]
            if not isinstance(photo_uuid, str) or not photo_uuid:
                raise ValueError("photo_uuid must be a nonempty string")
            record = self.wb.preview_photo(photo_uuid, size=catalog_edge, force=False)
            image, color_policy = self._open_rgb(record["preview_path"], analysis_edge=analysis_edge)
            desc = {
                "kind": "catalog_photo_fast_preview",
                "photo_uuid": photo_uuid,
                "freshness": record.get("freshness", "unverified"),
                "method": record.get("method", "requestJpegThumbnail"),
                "color_space": "sRGB",
                "color_policy": (color_policy if color_policy == "embedded_icc_to_srgb"
                                 else "assumed_srgb_from_preview_contract"),
            }
        elif selector == "root":
            self._validate_source_keys(source, {"root", "name"},
                                       {"dir", "catalog_write"})
            catalog_write = source.get("catalog_write", "never")
            if catalog_write not in ("never", "allow"):
                raise ValueError("catalog_write must be never or allow")
            relative_dir = source.get("dir", "")
            if not isinstance(relative_dir, str):
                raise ValueError("dir must be a string")
            preview_edge = max(64, min(self.wb.presentation.get()["edit_render_max_edge"], 2048))
            record = self.wb.folders.preview(
                root=source["root"], rel=relative_dir, name=source["name"],
                client=self.wb.catalog_client(),
                edge=preview_edge, render="auto",
                catalog_write=(catalog_write == "allow"))
            served = self.wb.folders.preview_bytes(record["key"])
            if served is None:
                raise StoreError("预览字节不可用；请重新扫描该目录。")
            image, color_policy = self._open_rgb(served[0], analysis_edge=analysis_edge)
            desc = {"kind": "whitelisted_folder", "root": source["root"],
                    "name": source["name"], "dir": relative_dir,
                    "method": record.get("method"), "color_space": "sRGB",
                    "color_policy": (color_policy
                                     if color_policy == "embedded_icc_to_srgb"
                                     else "assumed_srgb_from_folder_preview_contract")}
        else:
            self._validate_source_keys(source, {"episode_id", "name"})
            image, desc = self.wb.image_tools.load(source, analysis_edge=analysis_edge)
        return image, desc

    def image_measure(self, source, roi=None, points=None, sample_radius=2,
                      grid=False, analysis_edge=ANALYSIS_MAX_EDGE) -> dict:
        """Return deterministic measurements for exactly one explicitly addressed image."""
        _check_edge(analysis_edge, name="analysis_edge")
        image, provenance = self._source_image(source, catalog_edge=min(analysis_edge, 2048),
                                               analysis_edge=analysis_edge)
        return measure_image(image, provenance, roi=roi, points=points,
                             sample_radius=sample_radius, grid=grid,
                             analysis_edge=analysis_edge)

    def color_patch_measure(self, source, patches) -> dict:
        """Sample caller-marked patches at the available decoded resolution."""
        image, provenance = self._source_image(source)
        return measure_patches(image, provenance, patches)

    @staticmethod
    def digital_color_references(patches) -> dict:
        """Convert supplied reference values to a small numeric sRGB table."""
        return digital_references(patches)

    def color_region_compare(self, baseline, candidate, regions,
                             include_overlay=False) -> dict:
        """Reuse baseline-selected sample tiles on the same-crop candidate."""
        self._validate_compare_source(baseline)
        self._validate_compare_source(candidate)
        left_image, left_provenance = self._source_image(baseline)
        right_image, right_provenance = self._source_image(candidate)
        result = compare_region_signatures(left_image, left_provenance,
                                           right_image, right_provenance, regions)
        if include_overlay:
            result["overlay_jpeg"] = region_overlay(left_image, result["regions"])
        return result

    @staticmethod
    def _validate_compare_source(source):
        """Accept only immutable/persisted renders; never trigger a fresh preview."""
        if not isinstance(source, dict) or not source:
            raise ValueError("comparison source must be a nonempty object")
        if "episode_id" not in source:
            raise ValueError("comparison source must be a published episode render")
        MediaTools._validate_source_keys(source, {"episode_id", "name"})

    def image_compare(self, left, right, mode="distribution", roi=None,
                      max_edge=512) -> dict:
        """Compare two persisted native renders without selecting a preferred side."""
        # The shared comparison loader validates both addresses and resolves
        # version shortcuts without exposing live catalog or folder sources.
        return self.wb.image_tools.compare(
            left, right,
            mode=mode, roi=roi, max_edge=max_edge)

