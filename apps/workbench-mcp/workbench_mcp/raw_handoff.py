"""Read-only, local RAW reference and a versioned settings packet. No editor control."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from lr_ops.sidecar import RAW_SUFFIXES
from workbench.studio.engine import fingerprint
from workbench.xmp_full import serialize_full_settings
from .local_media import publish_image


def prepare(wb, photo_uuid):
    if not isinstance(photo_uuid,str) or not photo_uuid.strip():
        raise ValueError("photo_uuid required")
    client = wb.catalog_client()
    if urlsplit(client.client.base).hostname not in {"localhost","127.0.0.1","::1"}:
        raise ValueError("RAW handoff requires a local Lightroom target")
    snap = client.run("get_develop_snapshot", {"photo_uuid":photo_uuid, "raw_handoff":True})
    info = snap["photo"]
    if (info["uuid"] != photo_uuid or not info.get("master_uuid") or not client.catalog_identity
            or not isinstance(snap.get("settings"),dict)):
        raise ValueError("Incomplete or mismatched Catalog snapshot")
    if not snap.get("raw_path"):
        raise ValueError("Load the Lightroom plugin with raw_handoff support. Do not guess the file path.")
    path = Path(snap["raw_path"])
    if (not path.is_absolute() or path.is_symlink() or not path.is_file()
            or path.suffix.lower() not in RAW_SUFFIXES | {".dng"}):
        raise ValueError("Expected an available local RAW original")
    settings = snap["settings"]
    packet = serialize_full_settings(settings, name="ToneRelay RAW")
    data = packet["xmp"].encode("utf-8")
    stat = path.stat()
    record = dict(handoff="raw_xmp", catalog_identity=client.catalog_identity,
                  photo_uuid=photo_uuid, master_uuid=info["master_uuid"], raw_path=str(path),
                  source_bytes=stat.st_size, source_mtime_ns=stat.st_mtime_ns,
                  xmp_sha256=hashlib.sha256(data).hexdigest(),
                  settings_sha256=fingerprint(settings),
                  omitted={k:v for k,v in packet.items() if k.startswith("skipped_") and v})
    receipt = json.dumps(record, ensure_ascii=False, sort_keys=True).encode()
    key = hashlib.sha256(receipt).hexdigest()
    folder = wb.store.root
    for component in ("exports", "raw-xmp", key):
        folder = folder / component
        if folder.is_symlink():
            raise ValueError("Refuse linked handoff directory")
        folder.mkdir(mode=0o700, exist_ok=True)
    for name, blob in ((path.with_suffix(".xmp").name, data), ("handoff.json", receipt)):
        dest = folder / name
        if dest.is_symlink() or (dest.exists() and dest.read_bytes()!=blob):
            raise ValueError("Modified handoff file. Preserve it and review the existing packet.")
        if not dest.exists():
            publish_image(dest,blob)
    return {
        **record,
        "handoff_id": key,
        "xmp_path": str(folder / path.with_suffix(".xmp").name),
        "receipt_path": str(folder / "handoff.json"),
        "status": "prepared",
        "rendered": False,
        "opened": False,
        "limits": "Load xmp_path separately if needed. Verify settings in the receiving editor.",
    }
