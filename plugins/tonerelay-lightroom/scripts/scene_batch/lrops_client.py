"""Standalone HTTP client for ToneRelay's local lr-ops Lightroom bridge."""
from __future__ import annotations

import json
import ipaddress
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

DEFAULT_BASE = "http://127.0.0.1:17777"
MAX_BATCH_COMMANDS = 64


def validate_bridge_base(base: str) -> str:
    """Validate a Bridge origin before any configured token can be sent to it.

    Loopback HTTP is supported for the local Bridge. Explicit remote Runtime
    targets are supported only over HTTPS; credentials and URL path tricks are
    rejected because this client builds root-relative Bridge endpoints.
    """
    if not isinstance(base, str) or not base.strip():
        raise LrOpsError("Bridge base URL must be a non-empty URL")
    value = base.strip()
    try:
        parsed = urllib.parse.urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise LrOpsError(f"Invalid Bridge base URL: {exc}") from exc
    if parsed.scheme.lower() not in ("http", "https") or not host:
        raise LrOpsError("Bridge base URL must use http or https and include a hostname")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise LrOpsError("Bridge base URL must not contain userinfo")
    if parsed.query or parsed.fragment:
        raise LrOpsError("Bridge base URL must not contain a query or fragment")
    if parsed.path not in ("", "/"):
        raise LrOpsError("Bridge base URL must use the root path")
    if port is not None and not 1 <= port <= 65535:
        raise LrOpsError("Bridge base URL port must be between 1 and 65535")
    try:
        host_is_loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        host_is_loopback = host.lower() == "localhost"
    if not host_is_loopback and parsed.scheme.lower() != "https":
        raise LrOpsError("Remote Bridge targets require HTTPS so the Bridge token is not sent in cleartext")
    return f"{parsed.scheme.lower()}://{parsed.netloc}".rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward Bridge credentials through an HTTP redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

DENY_SETTINGS = frozenset({
    "PresetType", "Cluster", "UUID", "HasSettings", "CameraProfileDigest",
    "History", "Snapshots", "ToneCurveName", "ToneCurveName2012",
})

class LrOpsError(RuntimeError):
    """Error communicating with lr-ops bridge or executing a Lightroom command."""


class BatchExecutionError(LrOpsError):
    """Raised when command_batch stops at a specific 1-based failed_at_index."""

    def __init__(self, message: str, failed_at_index: int | None, results_so_far: list[dict]):
        super().__init__(message)
        self.failed_at_index = failed_at_index
        self.results_so_far = results_so_far


class JobTerminalError(LrOpsError):
    """An accepted job cannot produce a usable result; the caller must decide on recovery."""

    def __init__(self, message: str, *, job_id: str | None = None, job_status: str | None = None):
        super().__init__(message)
        self.job_id = job_id
        self.job_status = job_status


class JobNotFound(JobTerminalError):
    """The Bridge has no record of the requested job."""


class JobFailed(JobTerminalError):
    """The Bridge reported a terminal failed job; a new job may be submitted."""


class JobInterrupted(JobTerminalError):
    """The Bridge was interrupted after dispatch; the result is unknown and never replayed."""


class BatchUnknownError(LrOpsError):
    """A batch may have reached Lightroom, so it must only be looked up."""

    def __init__(
        self,
        request_id: str,
        message: str,
        *,
        job_id: str | None = None,
        job_status: str | None = None,
        terminal: bool = False,
    ):
        super().__init__(message)
        self.request_id = request_id
        self.job_id = job_id
        self.job_status = job_status
        self.terminal = terminal


def _env_fallback_config() -> dict:
    return {
        "base": validate_bridge_base(str(os.environ.get("LROPS_BASE") or DEFAULT_BASE)),
        "token": os.environ.get("LR_XMP_MIMIC_LOCAL_TOKEN"),
        "catalog_identity": None,
        "access_mode": None,
        "catalog_id": None,
    }


def _safe_home() -> Path | None:
    try:
        return Path.home()
    except RuntimeError:
        return None


def discover_tonerelay_config(config_path: Path | str | None = None) -> Path | None:
    """Locate ToneRelay's workbench config.json across platforms without hardcoded drive paths.

    Resolution order:
    1. Explicit ``config_path`` argument (returns None if explicitly passed path does not exist)
    2. ``TONERELAY_CONFIG`` environment variable (a broken locator is an error, never a fallback)
    3. ``TONERELAY_DATA_ROOT`` / ``LR_XMP_MIMIC_DATA_ROOT`` (``<root>/config.json``, ``<root>/workbench/config.json`` or ``<root>/data/workbench/config.json``)
    4. OS user application data dir (Windows ``%LOCALAPPDATA%``, macOS ``~/Library/Application Support``, Linux ``$XDG_DATA_HOME`` / ``~/.local/share``):
       managed install root ``<root>/config.json`` first, then legacy ``<root>/workbench/config.json`` / ``<root>/data/workbench/config.json``
    5. CWD relative (``./data/workbench/config.json``, ``./workbench/config.json``)
    """
    if config_path is not None:
        explicit = Path(config_path).expanduser()
        return explicit if explicit.is_file() else None

    candidates: list[Path] = []

    env_cfg = os.environ.get("TONERELAY_CONFIG")
    if env_cfg:
        env_path = Path(env_cfg).expanduser()
        if not env_path.is_file():
            raise LrOpsError(
                f"TONERELAY_CONFIG points to a missing config file: {env_path}; "
                "refusing to fall back to another ToneRelay Target or Catalog"
            )
        return env_path

    for root_var in ("TONERELAY_DATA_ROOT", "LR_XMP_MIMIC_DATA_ROOT"):
        root_val = os.environ.get(root_var)
        if root_val:
            root_path = Path(root_val).expanduser()
            candidates.append(root_path / "config.json")
            candidates.append(root_path / "workbench" / "config.json")
            candidates.append(root_path / "data" / "workbench" / "config.json")

    home = _safe_home()
    os_base: Path | None = None
    if sys.platform == "win32":
        local_raw = os.environ.get("LOCALAPPDATA")
        if local_raw:
            os_base = Path(local_raw) / "ToneRelay"
        elif home is not None:
            os_base = home / "AppData" / "Local" / "ToneRelay"
    elif sys.platform == "darwin":
        if home is not None:
            os_base = home / "Library" / "Application Support" / "ToneRelay"
    else:
        xdg_raw = os.environ.get("XDG_DATA_HOME")
        if xdg_raw:
            os_base = Path(xdg_raw) / "ToneRelay"
        elif home is not None:
            os_base = home / ".local" / "share" / "ToneRelay"

    if os_base is not None:
        # Managed macOS installs keep the only config at the install root.
        # Check it before legacy per-workbench layouts so an omitted --config
        # cannot silently bind a different Target or Catalog.
        candidates.append(os_base / "config.json")
        candidates.append(os_base / "workbench" / "config.json")
        candidates.append(os_base / "data" / "workbench" / "config.json")

    cwd = Path.cwd()
    candidates.append(cwd / "data" / "workbench" / "config.json")
    candidates.append(cwd / "workbench" / "config.json")

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def load_tonerelay_config(config_path: Path | str | None = None) -> dict:
    """Load active target settings from ToneRelay's shared workbench config.json."""
    if config_path is not None:
        explicit_path = Path(config_path).expanduser()
        if not explicit_path.is_file():
            raise LrOpsError(f"Explicit ToneRelay config path does not exist: {explicit_path}")
        resolved = explicit_path
    else:
        resolved = discover_tonerelay_config()
    if resolved is None:
        return _env_fallback_config()
    cfg = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise LrOpsError(f"ToneRelay config {resolved} must contain a JSON object")
    targets_cfg = cfg.get("targets") or {}
    if not isinstance(targets_cfg, dict):
        raise LrOpsError(f"ToneRelay config {resolved} has an invalid targets section")
    active_id = targets_cfg.get("active")
    targets = targets_cfg.get("targets") or []
    if not isinstance(targets, list):
        raise LrOpsError(f"ToneRelay config {resolved} targets.targets must be a list")
    matching = [t for t in targets if isinstance(t, dict) and t.get("id") == active_id]
    if len(matching) != 1:
        raise LrOpsError(
            f"ToneRelay config {resolved} active id {active_id!r} resolves to {len(matching)} targets; "
            "set targets.active to one unique target id or pass a valid --config."
        )
    target = matching[0]
    return {
        "base": validate_bridge_base(str(target.get("base") or os.environ.get("LROPS_BASE") or DEFAULT_BASE)),
        "token": target.get("token") if target.get("token") is not None else os.environ.get("LR_XMP_MIMIC_LOCAL_TOKEN"),
        "catalog_identity": target.get("catalog_identity"),
        "access_mode": target.get("access_mode"),
        "catalog_id": target.get("catalog_id"),
    }


def validate_wb_patch(patch: dict, before_settings: dict) -> None:
    """Guard against partial WB updates on untouched 'As Shot' RAWs (which lack Temperature/Tint)."""
    if ("Temperature" in patch) ^ ("Tint" in patch):
        missing = "Tint" if "Temperature" in patch else "Temperature"
        if missing not in before_settings:
            raise ValueError(
                f"Cannot apply partial RAW WB patch: {missing} is absent on this 'As Shot' photo. "
                "Provide BOTH Temperature and Tint together."
            )
    if ("IncrementalTemperature" in patch) ^ ("IncrementalTint" in patch):
        missing = "IncrementalTint" if "IncrementalTemperature" in patch else "IncrementalTemperature"
        if missing not in before_settings:
            raise ValueError(
                f"Cannot apply partial rendered WB patch: {missing} is absent. "
                "Provide BOTH IncrementalTemperature and IncrementalTint together."
            )


class LrOpsBridgeClient:
    """Strict serial client for ToneRelay's lr-ops HTTP queue."""

    def __init__(
        self,
        base: str | None = None,
        token: str | None = None,
        catalog_identity: str | None = None,
        access_mode: str | None = None,
        config_path: Path | str | None = None,
    ):
        loaded = load_tonerelay_config(config_path)
        self.base = validate_bridge_base(base or loaded["base"] or DEFAULT_BASE)
        self.token = token if token is not None else loaded.get("token")
        self.catalog_identity = catalog_identity if catalog_identity is not None else loaded.get("catalog_identity")
        self.access_mode = access_mode if access_mode is not None else loaded.get("access_mode")

    def _request(self, method: str, path: str, body: dict | None = None, timeout: float = 15.0) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("X-LR-XMP-Token", self.token)
        try:
            with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise LrOpsError(f"lr-ops HTTP {exc.code} at {self.base}{path}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise LrOpsError(f"lr-ops unreachable at {self.base}: {exc}") from exc

    def health(self) -> dict:
        return self._request("GET", "/health", timeout=5.0)

    def _attach_envelope(self, params: dict | None) -> dict:
        out = dict(params or {})
        if self.catalog_identity and "expected_catalog_identity" not in out:
            out["expected_catalog_identity"] = self.catalog_identity
        if self.access_mode and "expected_access_mode" not in out:
            out["expected_access_mode"] = self.access_mode
        return out

    def _wait_for_job(
        self,
        command: str,
        job_id: str,
        *,
        timeout: float = 120.0,
        poll_interval: float = 0.25,
    ) -> dict:
        """Wait for an already accepted job without ever submitting it again."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                job = self._request("GET", f"/jobs/{job_id}")
            except LrOpsError as exc:
                cause = exc.__cause__
                if isinstance(cause, urllib.error.HTTPError) and cause.code == 404:
                    raise JobNotFound(
                        f"Job {job_id} ({command}) was not found on the current Bridge",
                        job_id=job_id,
                        job_status="not_found",
                    ) from exc
                raise
            status = job.get("status")
            if status == "interrupted":
                detail = job.get("error") or "bridge restarted after dispatch; result unknown"
                raise JobInterrupted(
                    f"Job {job_id} ({command}) interrupted; never replaying: {detail}",
                    job_id=job_id,
                    job_status=status,
                )
            if status in ("done", "failed"):
                result = job.get("result") or {}
                if not result.get("ok"):
                    msg = str(result.get("error") or "unknown bridge command error")
                    if command == "command_batch":
                        raise BatchExecutionError(
                            msg,
                            result.get("failed_at_index"),
                            result.get("results_so_far") or [],
                        )
                    raise JobFailed(
                        f"{command} failed: {msg}",
                        job_id=job_id,
                        job_status=status,
                    )
                return result.get("data") or {}
            if time.monotonic() >= deadline:
                raise LrOpsError(f"Job {job_id} ({command}) timed out after {timeout}s")
            time.sleep(poll_interval)

    def _submit_and_wait(
        self,
        command: str,
        params: dict,
        *,
        timeout: float = 120.0,
        group: str = "scene-batch",
        poll_interval: float = 0.25,
        on_job_id: Callable[[str], None] | None = None,
    ) -> dict:
        resp = self._request("POST", "/jobs", {"command": command, "params": params, "group": group})
        job_id = resp.get("job_id")
        if not job_id:
            raise LrOpsError(f"Bridge returned no job_id for {command}: {resp}")
        if on_job_id is not None:
            try:
                on_job_id(job_id)
            except Exception as exc:
                raise LrOpsError(
                    f"{command} was accepted as job {job_id}, but its ID could not be saved: {exc}"
                ) from exc
        return self._wait_for_job(command, job_id, timeout=timeout, poll_interval=poll_interval)

    def resume_export(
        self,
        job_id: str,
        *,
        timeout: float = 180.0,
        poll_interval: float = 0.25,
    ) -> dict:
        """Read an accepted export job by ID; never resubmits by itself."""
        return self._wait_for_job(
            "export_preview", job_id, timeout=timeout, poll_interval=poll_interval,
        )

    def probe(self, timeout: float = 15.0) -> dict:
        """Probe Lightroom plugin, verify open/authorized catalog, and bind missing identity."""
        params = {}
        if self.catalog_identity:
            params["expected_catalog_identity"] = self.catalog_identity
        if self.access_mode:
            params["expected_access_mode"] = self.access_mode
        data = self._submit_and_wait("probe_client", params, timeout=timeout)
        if not data.get("catalog_open"):
            raise LrOpsError("Lightroom has no open Catalog.")
        if not data.get("catalog_authorized"):
            raise LrOpsError(f"Active Catalog is not authorized (access_mode={data.get('access_mode')}).")
        if self.catalog_identity and data.get("catalog_identity") != self.catalog_identity:
            raise LrOpsError(
                f"Catalog identity mismatch: expected {self.catalog_identity}, "
                f"active {data.get('catalog_identity')}"
            )
        if not self.catalog_identity:
            self.catalog_identity = data.get("catalog_identity")
        if not self.access_mode:
            self.access_mode = data.get("access_mode")
        return data

    def run_command(
        self,
        command: str,
        params: dict | None = None,
        *,
        timeout: float = 120.0,
        group: str = "scene-batch",
        on_job_id: Callable[[str], None] | None = None,
    ) -> dict:
        if command == "command_batch":
            raise LrOpsError("Use make_batch_payload/run_batch for idempotent, persisted command_batch writes")
        return self._submit_and_wait(
            command, self._attach_envelope(params), timeout=timeout, group=group,
            on_job_id=on_job_id,
        )

    @staticmethod
    def _validate_batch_payload(payload: dict) -> tuple[str, dict, str]:
        if not isinstance(payload, dict) or payload.get("command") != "command_batch":
            raise ValueError("Expected a persisted command_batch payload")
        params = payload.get("params")
        if not isinstance(params, dict):
            raise ValueError("command_batch payload params must be an object")
        request_id = params.get("request_id")
        try:
            outer_uuid = uuid.UUID(request_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("command_batch request_id must be a UUID") from exc
        catalog_identity = params.get("expected_catalog_identity")
        access_mode = params.get("expected_access_mode")
        if not catalog_identity or not access_mode:
            raise ValueError("command_batch requires an expected Catalog identity and access mode")
        commands = params.get("commands")
        if not isinstance(commands, list) or not commands:
            raise ValueError("command_batch requires at least one nested command")
        if len(commands) > MAX_BATCH_COMMANDS:
            raise ValueError(f"command_batch limit is {MAX_BATCH_COMMANDS}, got {len(commands)}")
        nested_ids: set[str] = set()
        for index, command in enumerate(commands, start=1):
            nested_params = command.get("params") if isinstance(command, dict) else None
            if not isinstance(command, dict) or command.get("command") != "apply_candidate" or not isinstance(nested_params, dict):
                raise ValueError(f"command_batch entry {index} must be an apply_candidate object")
            nested_id = nested_params.get("request_id")
            try:
                nested_uuid = uuid.UUID(nested_id)
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValueError(f"command_batch entry {index} request_id must be a UUID") from exc
            nested_canonical = str(nested_uuid)
            if nested_uuid == outer_uuid or nested_canonical in nested_ids:
                raise ValueError("Outer and nested command_batch request_ids must all be unique")
            nested_ids.add(nested_canonical)
            if (
                nested_params.get("expected_catalog_identity") != catalog_identity
                or nested_params.get("expected_access_mode") != access_mode
                or nested_params.get("require_in_place_guard") is not True
                or nested_params.get("field_guard_v1") is not True
                or not isinstance(nested_params.get("expected_settings_snapshot"), dict)
                or not isinstance(nested_params.get("settings"), dict)
                or not nested_params.get("photo_uuid")
            ):
                raise ValueError(f"command_batch entry {index} is missing its guarded Catalog-bound write contract")
        return request_id, params, str(payload.get("group") or "scene-batch")

    def make_batch_payload(
        self,
        commands: list[dict],
        request_id: str,
        *,
        group: str = "scene-batch",
    ) -> dict:
        """Build the exact outer payload persisted before a batch is submitted."""
        if not commands:
            raise ValueError("command_batch requires at least one command")
        if len(commands) > MAX_BATCH_COMMANDS:
            raise ValueError(f"command_batch limit is {MAX_BATCH_COMMANDS}, got {len(commands)}")
        try:
            uuid.UUID(request_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("command_batch request_id must be a UUID") from exc
        params = self._attach_envelope({"commands": commands, "request_id": request_id})
        if not params.get("expected_catalog_identity") or not params.get("expected_access_mode"):
            raise LrOpsError("Cannot submit a batch without a probed Catalog identity and access mode")
        payload = {"command": "command_batch", "params": params, "group": group}
        self._validate_batch_payload(payload)
        return payload

    def run_batch(
        self,
        payload: dict,
        *,
        submit: bool,
        allow_create_if_missing: bool = True,
        timeout: float = 180.0,
        poll_interval: float = 0.25,
        on_job_id: Callable[[str], None] | None = None,
    ) -> list[dict]:
        """Submit or reconcile an exact saved batch using its idempotent request_id.

        A retry may POST only the exact saved payload and same UUID. The bridge
        returns the existing job for a duplicate ID/payload pair. An interrupted
        job is never posted again.
        """
        request_id, params, group = self._validate_batch_payload(payload)
        if (
            not self.catalog_identity
            or not self.access_mode
            or params.get("expected_catalog_identity") != self.catalog_identity
            or params.get("expected_access_mode") != self.access_mode
        ):
            raise LrOpsError("Saved command_batch payload does not match the probed Catalog and access mode")

        def _post_exact_payload() -> str:
            try:
                response = self._request("POST", "/jobs", payload)
                created_job_id = response.get("job_id")
                if not created_job_id:
                    raise LrOpsError(f"Bridge returned no job_id for command_batch: {response}")
            except Exception as exc:
                raise BatchUnknownError(
                    request_id,
                    f"Batch submission outcome is unknown for request_id {request_id}: {exc}",
                ) from exc
            if on_job_id is not None:
                try:
                    on_job_id(created_job_id)
                except Exception as exc:
                    raise BatchUnknownError(
                        request_id,
                        f"Batch {request_id} was accepted as job {created_job_id}, but local state could not be saved: {exc}",
                        job_id=created_job_id,
                    ) from exc
            return created_job_id

        job_id: str | None = None
        if submit:
            job_id = _post_exact_payload()
        else:
            try:
                lookup = self._request("GET", f"/jobs/lookup?request_id={request_id}")
            except Exception as exc:
                raise BatchUnknownError(
                    request_id,
                    f"Could not reconcile batch request_id {request_id}: {exc}",
                ) from exc
            jobs = lookup.get("jobs") or []
            matches = [
                job for job in jobs
                if job.get("command") == "command_batch"
                and (job.get("group") or "scene-batch") == group
                and job.get("params") == params
            ]
            if not jobs:
                # A crash may have happened after the durable local save but before
                # the first POST. Reuse the exact payload and ID: the bridge's
                # command_batch idempotency returns an already accepted job.
                if not allow_create_if_missing:
                    raise BatchUnknownError(
                        request_id,
                        f"No Bridge job is currently visible for saved batch {request_id}; not creating a new job.",
                        job_status="lookup_missing",
                    )
                job_id = _post_exact_payload()
            elif len(matches) != 1:
                raise BatchUnknownError(
                    request_id,
                    f"Batch request_id {request_id} resolved to {len(matches)} exact matching jobs; not replaying.",
                    terminal=True,
                    job_status="request_id_conflict" if jobs else None,
                )
            else:
                job_id = matches[0].get("job_id")
                if not job_id:
                    raise BatchUnknownError(request_id, f"Lookup returned no job_id for request_id {request_id}.")
                if on_job_id is not None:
                    try:
                        on_job_id(job_id)
                    except Exception as exc:
                        raise BatchUnknownError(
                            request_id,
                            f"Could not persist reconciled job {job_id}: {exc}",
                            job_id=job_id,
                        ) from exc

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                job = self._request("GET", f"/jobs/{job_id}")
            except Exception as exc:
                raise BatchUnknownError(
                    request_id,
                    f"Could not read batch job {job_id}; request outcome remains unknown: {exc}",
                    job_id=job_id,
                ) from exc
            status = job.get("status")
            if status == "interrupted":
                detail = job.get("error") or "bridge restarted after dispatch; result unknown"
                raise BatchUnknownError(
                    request_id,
                    f"Batch {request_id} (job {job_id}) interrupted; never replaying: {detail}",
                    job_id=job_id,
                    job_status=status,
                    terminal=True,
                )
            if status in ("done", "failed"):
                result = job.get("result") or {}
                if not result.get("ok"):
                    raise BatchExecutionError(
                        str(result.get("error") or "unknown command_batch error"),
                        result.get("failed_at_index"),
                        result.get("results_so_far") or [],
                    )
                data = result.get("data") or {}
                return data.get("results") or []
            if status not in ("queued", "dispatched", "finalizing"):
                raise BatchUnknownError(
                    request_id,
                    f"Batch {request_id} has unrecognized job status {status!r}; not replaying.",
                    job_id=job_id,
                    job_status=status,
                )
            time.sleep(poll_interval)
        raise BatchUnknownError(
            request_id,
            f"Batch {request_id} (job {job_id}) did not reach a terminal state within {timeout}s; not replaying.",
            job_id=job_id,
            job_status=status,
        )

    def fetch_output(self, output_ref: str, destination: Path, timeout: float = 60.0) -> Path:
        req = urllib.request.Request(self.base + f"/files/{output_ref}/output", method="GET")
        if self.token:
            req.add_header("X-LR-XMP-Token", self.token)
        try:
            with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as resp:
                content = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            raise LrOpsError(f"fetch_output HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise LrOpsError(f"fetch_output unreachable: {exc}") from exc
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        return destination

    def list_catalog_folders(self, name_contains: str = "", depth: int = 4, limit: int = 200) -> list[dict]:
        out = self.run_command(
            "list_catalog_folders",
            {"name_contains": name_contains, "depth": depth, "limit": limit, "offset": 0},
        )
        return out.get("folders") or []

    def list_folder_photos(
        self,
        folder_ids: list[str],
        *,
        include_subfolders: bool = False,
        include_virtual_copies: bool = True,
    ) -> list[dict]:
        out = self.run_command(
            "list_folder_photos",
            {
                "folder_ids": folder_ids,
                "include_subfolders": include_subfolders,
                "include_virtual_copies": include_virtual_copies,
            },
        )
        return out.get("photos") or []

    def get_photo_marks(self, photo_uuids: list[str]) -> list[dict]:
        results = []
        for i in range(0, len(photo_uuids), 200):
            chunk = photo_uuids[i:i + 200]
            out = self.run_command("get_photo_marks", {"photo_uuids": chunk})
            results.extend(out.get("results") or [])
        return results

    def get_develop_snapshot(self, photo_uuid: str) -> dict:
        return self.run_command("get_develop_snapshot", {"photo_uuid": photo_uuid})

    def create_virtual_copy(self, source_uuid: str, name: str = "TRLR Scene") -> dict:
        return self.run_command("create_virtual_copy", {"photo_uuid": source_uuid, "name": name})

    def export_preview(
        self,
        photo_uuid: str,
        long_edge: int = 0,
        timeout: float = 180.0,
        *,
        on_job_id: Callable[[str], None] | None = None,
    ) -> dict:
        return self.run_command(
            "export_preview",
            {"photo_uuid": photo_uuid, "long_edge": long_edge},
            timeout=timeout,
            on_job_id=on_job_id,
        )
