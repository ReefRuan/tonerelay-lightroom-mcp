"""Job queue and HTTP front for the Lightroom bridge.

Wire protocol (all JSON):

    GET  /health                      -> {"ok": true, "queued": n, "version": ..., "source_sha256": ...}
    POST /jobs                        <- {"command": str, "params": {...}, "group": str?}
                                     -> {"job_id": "..."}
    GET  /jobs/<id>                   -> full job record including result
    GET  /jobs/next                   -> oldest queued job, or empty body
    POST /jobs/<id>/result            <- {"ok": bool, "data"|"error": ...}

Two extensions keep Lightroom's strictly serial execution usable:

* ``command_batch`` -- one queue item whose params carry
  ``{"commands": [{"command": ..., "params": {...}}, ...]}``. The plugin runs
  the whole batch under a single catalog write gate, so a logical operation
  (read back, copy, write, render) cannot be interleaved with another
  caller's jobs. A failure stops the batch and posts
  ``{"ok": false, "error": ..., "failed_at_index": n, "results_so_far": [...]}``.
* ``group`` -- an optional caller-chosen string (session/episode id). Queued
  jobs are dispatched round-robin across groups, oldest first within a group,
  so one caller's 80-job render burst cannot starve another caller's export.
  Jobs without a group share the ``default`` group; a single group degrades
  to the exact FIFO behaviour the queue always had.

    POST /files                                 raw bytes + ?name= -> {"stage_id": ...}
    GET  /files/<job_id>/output                  -> bytes the plugin produced
    GET  /files/<stage_id>/input/<name>          -> bytes that were uploaded
    DELETE /files/<stage_id>                     -> drop a stage early

Files cross the wire, not paths. The two commands that used to take a path from
the caller now take a handle instead::

    import_photo  {"stage_id": "<id from POST /files>"}     (was: {"path": ...})
    export_preview {...}  ->  {"output_ref": "<job_id>"}    (was: {"output_path": ...})

so ``export_preview`` no longer accepts a caller-chosen ``output_dir``: the
bridge picks it, which is what removes the shared-disk assumption.

When config.json bridge.token (or the unmanaged environment token) is set, only /health stays anonymous. Job reads,
every POST and DELETE, and file reads all require the X-LR-XMP-Token header,
including GET /jobs/<id>, the plugin's GET /jobs/next, and
POST /jobs/<id>/result.

/jobs was previously exempt, which left command submission open to any host
that could reach the port. That was harmless only for as long as HOST stayed
loopback; the moment the service is bound to a LAN address (so a workbench on
another machine can drive this Lightroom), an unauthenticated /jobs is a
remote write channel into the catalog. The same reasoning applies to /files:
those bytes are the user's photographs. The token is the same one the plugin
reads from local-token.txt and the managed workbench reads from config.json.

When no Bridge token is configured the service stays open, so same-machine
development needs no configuration. Set it deliberately when exposing the port.

File staging lives in :mod:`lr_ops.staging`; this module only routes to it and
applies the token. See that module for why paths are resolved bridge-side.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .configuration import active_store, runtime_data_root
from .console_info import is_loopback, show_bridge_startup
from .bridge_lifecycle import bridge_lock, path_fingerprint
from . import __version__

from .staging import BATCH_COMMAND, OUTPUT_COMMANDS, Staging, StagingError
from .sidecar import SIDECAR_COMMANDS, SidecarError, finalize_result, validate_request, writes
from .native_mask import COMMAND as NATIVE_MASK_COMMAND, validate_request as validate_native_mask, writes as native_mask_writes

_CONFIG = active_store()
_BRIDGE = _CONFIG.read()["bridge"] if _CONFIG else None
HOST = _BRIDGE["host"] if _BRIDGE else os.environ.get("LR_XMP_MIMIC_BRIDGE_HOST") or "127.0.0.1"
PORT = _BRIDGE["port"] if _BRIDGE else int(os.environ.get("LR_XMP_MIMIC_BRIDGE_PORT") or 17777)
JOB_TIMEOUT_SEC = 120
# Same ceiling the workbench applies to its own uploads, so a file that the
# workbench accepted is never rejected here for being too large.
MAX_UPLOAD_BYTES = 200 * 1024 * 1024

# A batch is one logical operation, not a way to dump a whole session into a
# single queue item -- the fairness below only works when bursts stay split
# into individual jobs. Keep batches short.
MAX_BATCH_COMMANDS = 64
# Keep aligned with Commands.BATCH_WRITE_GATED plus the catalog-creating
# create_virtual_copy command, which cannot run inside a Catalog write gate.
BATCH_MUTATING_COMMANDS = frozenset({
    "apply_candidate", "create_virtual_copy", "import_photo", "import_photos",
    "reset_to_baseline",
})

# Jobs submitted without a group share this one, which keeps the historical
# pure-FIFO behaviour for every client that predates grouping.
DEFAULT_GROUP = "default"


def source_fingerprint(package_root: Path) -> str | None:
    """Opaque startup identity; keep in sync with standalone bootstrap."""
    try:
        files = sorted(package_root.rglob("*.py"))
        if not files:
            return None
        digest = hashlib.sha256()
        for path in files:
            relative = path.relative_to(package_root).as_posix().encode("utf-8")
            content = path.read_bytes()
            digest.update(relative + b"\0" + hashlib.sha256(content).digest())
        return digest.hexdigest()
    except OSError:
        return None


# Capture once at import, never recalculate after files are updated on disk.
SOURCE_SHA256 = source_fingerprint(Path(__file__).resolve().parent)


class QueuePersistenceError(RuntimeError):
    """The queue could not durably record a state transition."""

DATA_ROOT = runtime_data_root()
LOG_DIR = DATA_ROOT / "lr-ops"
STAGING_DIR = LOG_DIR / "staging"


class QueueCapacityError(RuntimeError):
    pass


class RequestValidationError(ValueError):
    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.body = {"error": message, "code": code, **details}


JSON_TYPES = {dict: "object", list: "array", str: "string", bool: "boolean",
              int: "number", float: "number", type(None): "null"}


def invalid_field(body, key, expected, *, field=None):
    field = field or key
    if key not in body:
        return RequestValidationError("missing_field", f"Field '{field}' is required.",
                                      field=field, expected=expected, received="missing")
    value = body[key]
    value = body[key]
    received = "empty string" if value == "" else JSON_TYPES[type(value)]
    return RequestValidationError("invalid_field", f"Field '{field}' must be {expected}; received {received}.",
                                  field=field, expected=expected, received=received)


class JobQueue:
    def __init__(self, log_dir: Path = LOG_DIR):
        self._lock = threading.Lock()
        # Both conditions release the existing queue lock while sleeping.
        self._ready = threading.Condition(self._lock)
        self._settled = threading.Condition(self._lock)
        self._finalizer_lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._order: list[str] = []
        self._queued: dict[str, None] = {}
        self._dispatched: set[str] = set()
        self._poller_epochs: dict[str, int] = {}
        # Group -> last dispatch sequence. Never-dispatched groups sort as 0,
        # ahead of any group that has had a turn, so a latecomer is not
        # punished for jobs that ran before it existed. Logical turns do not
        # collide when wall-clock timestamps are equal or move backwards.
        self._group_last_dispatch: dict[str, int] = {}
        self._dispatch_sequence = 0
        self._log_dir = log_dir
        self._load()

    @property
    def _journal(self) -> Path:
        return self._log_dir / "jobs.jsonl"

    def _load(self) -> None:
        """Recover facts without ever replaying an uncertain LR command.

        The journal stores the latest snapshot for each job. A bridge restart
        turns a job that was handed to Lightroom into ``interrupted``; only
        jobs that had never been dispatched remain eligible for polling.
        """
        if not self._journal.exists():
            return
        if not self._journal.is_file():
            raise QueuePersistenceError("job journal is not a file")
        latest: dict[str, dict] = {}
        try:
            text = self._journal.read_text(encoding="utf-8")
        except OSError as exc:
            raise QueuePersistenceError("job journal unavailable") from exc
        if text and not text.endswith("\n"):
            raise QueuePersistenceError("job journal has an incomplete final record")
        lines = text.splitlines()
        for line in lines:
            try:
                row = json.loads(line)
            except (TypeError, ValueError) as exc:
                raise QueuePersistenceError("job journal is corrupt") from exc
            if not isinstance(row, dict) or not isinstance(row.get("job_id"), str):
                raise QueuePersistenceError("job journal is corrupt")
            latest[row["job_id"]] = row
        for job in latest.values():
            if job.get("status") in ("dispatched", "finalizing"):
                job = {**job, "interrupted_from": job["status"], "status": "interrupted",
                       "interrupted_at": time.time(),
                       "error": "bridge restarted after dispatch; result unknown"}
            self._jobs[job["job_id"]] = job
        cancelled_requests = {j['params'].get('request_id') for j in self._jobs.values()
                              if j['command'] == 'cancel_request'}
        for job_id, job in list(self._jobs.items()):
            if (job['command'] == 'apply_candidate' and job['status'] == 'queued'
                    and job['params'].get('request_id') in cancelled_requests):
                self._jobs[job_id] = {**job, 'status': 'failed',
                                     'result': {'ok': False, 'error': 'Request cancelled before SDK dispatch'}}
        # JSONL insertion order is the order in which the queue accepted jobs.
        self._order = list(self._jobs)
        self._queued = {job_id: None for job_id in self._order
                        if self._jobs[job_id]['status'] == 'queued'}
        for job in self._jobs.values():
            if 'poller_epoch' in job:
                catalog = job['poller_catalog']
                self._poller_epochs[catalog] = max(self._poller_epochs.get(catalog, 0), job['poller_epoch'])

    def submit(self, command: str, params: dict, group: str | None = None) -> str:
        job_id = str(uuid.uuid4())
        job = {
            "job_id": job_id,
            "command": command,
            "params": params,
            "group": group or DEFAULT_GROUP,
            "status": "queued",
            "created_at": time.time(),
            "result": None,
        }
        with self._lock:
            if command == 'probe_client':
                for pending_id in self._queued:
                    previous = self._jobs[pending_id]
                    if previous['command'] == command and previous['params'] == params:
                        return previous['job_id']
            request_id = params.get('request_id')
            if request_id:
                request_jobs = [previous for previous in self._jobs.values()
                                if previous['params'].get('request_id') == request_id]
                if command == BATCH_COMMAND:
                    if any(previous['command'] != BATCH_COMMAND for previous in request_jobs):
                        raise ValueError('request_id already used for a different command')
                    if any(
                            previous['params'] != params
                            or previous.get('group', DEFAULT_GROUP) != job['group']
                            for previous in request_jobs):
                        raise ValueError('command_batch request_id reused with different payload')
                    if len(request_jobs) > 1:
                        raise ValueError('command_batch request_id already identifies multiple jobs')
                    if request_jobs:
                        return request_jobs[0]['job_id']
                elif any(previous['command'] == BATCH_COMMAND for previous in request_jobs):
                    raise ValueError('request_id already used for command_batch')
                for previous in self._jobs.values():
                    if (command == 'apply_candidate' and previous['command'] == 'cancel_request'
                            and previous['params'].get('request_id') == request_id):
                        if any(params.get(key) != previous['params'].get(key)
                               for key in ('photo_uuid', 'expected_catalog_identity')):
                            raise ValueError('Cancellation scope differs from the submitted job')
                        return previous['job_id']
                for previous in self._jobs.values():
                    if (command == 'apply_candidate' and previous['command'] == command
                            and previous['params'].get('request_id') == request_id):
                        if previous['params'] != params:
                            raise ValueError('request_id reused with different Develop arguments')
                        return previous['job_id']
            if ((command in SIDECAR_COMMANDS and writes(command, params))
                    or (command == NATIVE_MASK_COMMAND and native_mask_writes(params))):
                for previous in self._jobs.values():
                    if (previous["command"] in (*SIDECAR_COMMANDS, NATIVE_MASK_COMMAND)
                            and previous["params"].get("request_id") == params.get("request_id")):
                        if previous["command"] != command or previous["params"] != params:
                            raise ValueError("Sidecar/native mask request_id was reused with different arguments")
                        return previous["job_id"]
            if len(self._queued) >= 256:
                raise QueueCapacityError('Shared Lightroom queue is full; wait for existing jobs')
            self._append_log(job)
            self._jobs[job_id] = job
            self._order.append(job_id)
            self._queued[job_id] = None
            self._ready.notify_all()
        return job_id

    def wait_for_work(self, epoch, catalog):
        # A waiting request can only signal the caller to poll again. Never
        # claim a write on an old HTTP request (or a retired poller epoch).
        with self._ready:
            if epoch != self._poller_epochs.get(catalog):
                return False
            self._ready.wait_for(lambda: bool(self._queued), timeout=0.5)
            return epoch == self._poller_epochs.get(catalog)

    def next_queued(self, epoch: int | None = None, catalog: str | None = None) -> dict | None:
        """Dispatch the oldest queued job of the least recently served group.

        Round-robin is between groups only; inside a group jobs stay FIFO.
        With a single group the group key is constant and the selection below
        reduces to the first queued job in submission order -- identical to
        the original pure-FIFO scan.
        """
        with self._lock:
            if epoch is not None:
                if epoch < self._poller_epochs.get(catalog, 0):
                    return None
                self._poller_epochs[catalog] = epoch
                # A serial poller only asks for new work when its previous SDK
                # call has returned. A newer incarnation with the same active
                # Catalog also crosses Lightroom's exclusive Catalog boundary.
                for old_id in tuple(self._dispatched):
                    old = self._jobs[old_id]
                    old_epoch = old.get('poller_epoch')
                    if old_epoch is not None and old_epoch <= epoch and old.get('poller_catalog') == catalog:
                        interrupted = {**old, 'status': 'interrupted', 'interrupted_from': 'dispatched',
                                       'interrupted_at': time.time(),
                                       'error': 'Lightroom resumed polling without a settled result'}
                        self._append_log(interrupted)
                        self._jobs[old_id] = interrupted
                        self._dispatched.remove(old_id)
                        self._settled.notify_all()
            pick: tuple[int, str] | None = None
            for job_id in self._queued:
                job = self._jobs[job_id]
                group = job.get("group") or DEFAULT_GROUP
                key = self._group_last_dispatch.get(group, 0)
                if pick is None or key < pick[0]:
                    pick = (key, job_id)
            if pick is None:
                return None
            job_id = pick[1]
            job = self._jobs[job_id]
            dispatched = {**job, "status": "dispatched", "dispatched_at": time.time()}
            if epoch is not None:
                dispatched.update(poller_epoch=epoch, poller_catalog=catalog)
            self._append_log(dispatched)
            self._jobs[job_id] = dispatched
            del self._queued[job_id]
            self._dispatched.add(job_id)
            self._dispatch_sequence += 1
            self._group_last_dispatch[job.get("group") or DEFAULT_GROUP] = self._dispatch_sequence
            return {
                "job_id": dispatched["job_id"],
                "command": dispatched["command"],
                "params": dispatched["params"],
            }

    def complete(self, job_id: str, payload: dict, finalize=None, receipt=None) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if job['status'] in ('done', 'failed'):
                return receipt is not None and job.get('result_receipt') == receipt
            if job['status'] == 'finalizing':
                return receipt is not None and job.get('result_receipt') == receipt
            if job['status'] not in ('dispatched', 'interrupted'):
                return False
            if (job['status'] == 'interrupted' and finalize is not None
                    and job.get('interrupted_from') != 'dispatched'):
                # Accept the SDK receipt even when an earlier Bridge version
                # did not retain it. The filesystem outcome stays interrupted.
                if receipt is None:
                    return False
                known_receipt = job.get('result_receipt')
                if known_receipt is not None:
                    return known_receipt == receipt
                job = {**job, 'result_receipt': receipt, '_sdk_result': payload}
                self._append_log(job)
                self._jobs[job_id] = job
                return True
            if finalize is not None:
                job = {**job, "status": "finalizing",
                       "result_receipt": receipt, "_sdk_result": payload}
                self._append_log(job)
                self._jobs[job_id] = job
                self._dispatched.discard(job_id)
            else:
                self._finish(job_id, job, payload, receipt)
                return True
        # File I/O may be slow. Keep serial sidecar writes without holding the
        # shared queue lock across filesystem work.
        try:
            with self._finalizer_lock:
                payload = finalize(job, payload)
        except Exception:
            with self._lock:
                interrupted = {**job, 'status': 'interrupted', 'interrupted_from': 'finalizing',
                               'interrupted_at': time.time(), 'error': 'File finalization outcome unknown'}
                self._append_log(interrupted)
                self._jobs[job_id] = interrupted
                self._settled.notify_all()
            raise
        with self._lock:
            self._finish(job_id, job, payload, receipt)
        return True

    def _finish(self, job_id, job, payload, receipt):
        snapshot = {**job, 'status': 'done' if payload.get('ok') else 'failed',
                    'result': payload, 'result_receipt': receipt, 'finished_at': time.time()}
        snapshot.pop('_sdk_result', None)
        self._append_log(snapshot)
        self._jobs[job_id] = snapshot
        self._dispatched.discard(job_id)
        self._settled.notify_all()

    @staticmethod
    def _public(job):
        return {key: value for key, value in job.items() if key != '_sdk_result'}

    def get(self, job_id: str, wait_ms: int = 0) -> dict | None:
        with self._settled:
            if wait_ms and job_id in self._jobs:
                self._settled.wait_for(
                    lambda: self._jobs[job_id]["status"] in ("done", "failed", "interrupted"),
                    timeout=min(wait_ms, 250) / 1000)
            job = self._jobs.get(job_id)
            return self._public(job) if job else None

    def cancel_request(self, request_id, photo_uuid, catalog_identity):
        """Atomically prevent a not-yet-dispatched write, including late POSTs.

        A persisted marker closes the submit/lookup race after a Runtime dies.
        Dispatched writes are never cancelled, replayed or unlocked by timeout.
        """
        with self._lock:
            jobs = [j for j in self._jobs.values()
                    if j['command'] in ('apply_candidate', 'cancel_request')
                    and j['params'].get('request_id') == request_id]
            for job in jobs:
                if (job['params'].get('photo_uuid') != photo_uuid
                        or job['params'].get('expected_catalog_identity') != catalog_identity):
                    raise ValueError('Cancellation scope differs from the original job')
            for job in jobs:
                if job['command'] == 'cancel_request':
                    return {'cancelled': True, 'marker_id': job['job_id']}
            for job in jobs:
                if job['status'] != 'queued':
                    return {'cancelled': False, 'job_id': job['job_id'], 'status': job['status']}
            marker = {'job_id': str(uuid.uuid4()), 'command': 'cancel_request',
                      'params': {'request_id': request_id, 'photo_uuid': photo_uuid,
                                 'expected_catalog_identity': catalog_identity},
                      'group': DEFAULT_GROUP, 'status': 'failed', 'created_at': time.time(),
                      'result': {'ok': False, 'error': 'Request cancelled before SDK dispatch'}}
            # Persist the marker first. A restart must not make old queued jobs
            # eligible again if writing their terminal snapshots is interrupted.
            self._append_log(marker)
            self._jobs[marker['job_id']] = marker
            self._order.append(marker['job_id'])
            for job in jobs:
                cancelled = {**job, 'status': 'failed', 'result': marker['result'], 'finished_at': time.time()}
                self._jobs[job['job_id']] = cancelled
                self._queued.pop(job['job_id'], None)
            self._settled.notify_all()
            return {'cancelled': True, 'marker_id': marker['job_id']}

    def status(self):
        with self._lock:
            jobs = [j for j in self._jobs.values() if j['status'] in ('queued', 'dispatched', 'finalizing', 'interrupted')]
            return {'queued': sum(j['status'] == 'queued' for j in jobs),
                    'jobs': [{key: j.get(key) for key in
                              ('job_id', 'command', 'group', 'status', 'created_at', 'dispatched_at')}
                             for j in jobs]}

    def find_request(self, request_id):
        with self._lock:
            return [self._public(job) for job in self._jobs.values()
                    if job.get('params', {}).get('request_id') == request_id]

    def queued_count(self) -> int:
        with self._lock:
            return len(self._queued)

    def _append_log(self, job: dict) -> None:
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            with self._journal.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(job, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            raise QueuePersistenceError("job journal unavailable") from exc


def _validate_batch(params: dict) -> None:
    """Reject malformed batches at submit time, not after dispatch.

    A bad single command fails inside Lightroom and reports back; a malformed
    batch would do the same, but it would also have held the serial queue for
    a round trip before anyone learned the payload was junk. Failing fast here
    keeps the wire contract honest: every entry needs a real command name, and
    nesting batches is rejected outright (the plugin has no nested runner).
    """
    entries = params.get("commands")
    if not isinstance(entries, list) or not entries:
        raise invalid_field(params, "commands", "a non-empty JSON array", field="params.commands")
    if len(entries) > MAX_BATCH_COMMANDS:
        raise RequestValidationError("batch_too_large", f"command_batch accepts at most {MAX_BATCH_COMMANDS} commands",
                                     field="params.commands", limit=MAX_BATCH_COMMANDS)
    mutates_catalog = False
    for index, entry in enumerate(entries):
        field = f"params.commands[{index}]"
        if not isinstance(entry, dict):
            received = JSON_TYPES[type(entry)]
            raise RequestValidationError("invalid_field", f"Field '{field}' must be a JSON object; received {received}.",
                                         field=field, expected="a JSON object", received=received)
        name = entry.get("command")
        if not isinstance(name, str) or not name:
            raise invalid_field(entry, "command", "a non-empty string", field=field + ".command")
        if name == BATCH_COMMAND:
            raise RequestValidationError("nested_batch", "command_batch cannot be nested", field=field + ".command")
        if name in (*SIDECAR_COMMANDS, NATIVE_MASK_COMMAND):
            raise RequestValidationError("standalone_command", "Submit sidecar and native-mask commands outside the batch.",
                                         field=field + ".command")
        mutates_catalog = mutates_catalog or name in BATCH_MUTATING_COMMANDS
        if "params" in entry and not isinstance(entry["params"], dict):
            raise invalid_field(entry, "params", "a JSON object", field=field + ".params")
        if name == "get_develop_snapshot" and "raw_handoff" in entry.get("params", {}):
            raise RequestValidationError("standalone_command", "Submit RAW handoff separately on loopback.",
                                         field=field + ".params.raw_handoff")
    request_id = params.get("request_id")
    if mutates_catalog and (not isinstance(request_id, str) or not request_id.strip()):
        if isinstance(request_id, str):
            raise RequestValidationError(
                "invalid_field",
                "Field 'params.request_id' must be a non-empty string for a batch that mutates the Catalog.",
                field="params.request_id", expected="a non-empty string",
                received="empty string" if request_id == "" else "blank string")
        raise invalid_field(params, "request_id", "a non-empty string", field="params.request_id")
    if mutates_catalog:
        try:
            uuid.UUID(request_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise RequestValidationError(
                "invalid_field",
                "Field 'params.request_id' must be a UUID string for a batch that mutates the Catalog.",
                field="params.request_id", expected="a UUID string", received=request_id,
            ) from exc


def _reject_json_constant(_):
    raise RequestValidationError("invalid_json", "JSON does not allow NaN or Infinity literals.")


def _verify_batch_outputs(staging: Staging, job_id: str, body: dict) -> dict:
    """Apply the output-path invariant to every file-producing batch entry.

    Mirrors the single-command handling on POST /jobs/<id>/result: a reported
    path outside the job's staged output directory turns the whole result into
    a failure, and verified paths are replaced by the job's ``output_ref``. A
    batch that produced several files still serves them one at a time --
    ``Staging.read_output`` reports the ambiguity instead of guessing.
    """
    data = dict(body.get("data") or {})
    results = data.get("results")
    if not isinstance(results, list):
        return body
    checked = []
    for entry in results:
        entry = dict(entry) if isinstance(entry, dict) else entry
        if (isinstance(entry, dict) and entry.get("ok")
                and entry.get("command") in OUTPUT_COMMANDS):
            payload = dict(entry.get("data") or {})
            staging.verify_output(job_id, payload.get("output_path"))
            payload.pop("output_path", None)
            payload["output_ref"] = job_id
            entry["data"] = payload
        checked.append(entry)
    data["results"] = checked
    return {"ok": True, "data": data}


def make_server(queue: JobQueue | None = None, port: int = PORT,
                host: str = HOST, staging: Staging | None = None) -> ThreadingHTTPServer:
    queue = queue or JobQueue()
    staging = staging or Staging(STAGING_DIR)
    token = _BRIDGE["token"] if _BRIDGE else os.environ.get("LR_XMP_MIMIC_LOCAL_TOKEN") or None

    class Handler(BaseHTTPRequestHandler):
        server_version = "lr-ops/0.1"

        def log_message(self, *args):  # keep stdout clean
            pass

        def _access(self, code: int):
            line = f"{time.strftime('%H:%M:%S')} {self.command} {self.path} -> {code}\n"
            try:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                with (LOG_DIR / "access.log").open("a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError:
                pass

        def _send(self, code: int, body: dict | None):
            self._access(code)
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def _send_bytes(self, code: int, filename: str, data: bytes):
            """Serve a staged artifact.

            Always attachment + nosniff: these bytes are user photographs, and
            the bridge should never let a browser decide to render them inline
            as something other than what they are.
            """
            self._access(code)
            self.send_response(code)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Staged-Filename", filename)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _read_json(self) -> dict:
            length_header = self.headers.get("Content-Length")
            try:
                length = int(length_header) if length_header is not None else 0
                if length < 0:
                    raise ValueError()
                raw = self.rfile.read(length)
            except (ValueError, OverflowError) as exc:
                raise RequestValidationError("invalid_content_length", "Content-Length must be a valid byte count.",
                                             field="Content-Length") from exc
            if not length:
                raise RequestValidationError("empty_body", "Send a UTF-8 encoded JSON object in the request body.")
            if len(raw) != length:
                raise RequestValidationError("incomplete_body", "Request body ended before Content-Length bytes were read.",
                                             expected_bytes=length, received_bytes=len(raw))
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RequestValidationError("invalid_utf8", f"Request body is not valid UTF-8 at byte {exc.start + 1}.",
                                             byte=exc.start + 1) from exc
            try:
                body = json.loads(decoded, parse_constant=_reject_json_constant)
            except json.JSONDecodeError as exc:
                message = f"Malformed JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}."
                raise RequestValidationError("invalid_json", message, line=exc.lineno, column=exc.colno) from exc
            except RequestValidationError:
                raise
            except (ValueError, RecursionError) as exc:
                raise RequestValidationError("invalid_json", "JSON contains an unsupported number or nesting depth.") from exc
            if not isinstance(body, dict):
                received = JSON_TYPES[type(body)]
                raise RequestValidationError("invalid_body_type", f"Request body must be a JSON object; received {received}.",
                                             expected="a JSON object", received=received)
            return body

        def _authorized(self) -> bool:
            if token is None:
                return True
            return self.headers.get("X-LR-XMP-Token") == token

        def do_DELETE(self):
            parts = self.path.split("?")[0].strip("/").split("/")
            if not self._authorized():
                self._send(403, {"error": "bad token"})
                return
            if len(parts) == 2 and parts[0] == "files":
                try:
                    staging.discard_input(parts[1])
                except StagingError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                self._send(200, {"ok": True})
                return
            self._send(404, {"error": "not found"})

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"ok": True, "queued": queue.queued_count(),
                                 "version": __version__, "source_sha256": SOURCE_SHA256,
                                 "data_root_sha256": path_fingerprint(DATA_ROOT),
                                 "credential_configured": bool(token)})
                return
            if self.path == "/bridge/identity":
                if not self._authorized():
                    self._send(403, {"error": "bad token"})
                    return
                self._send(200, {"ok": True})
                return
            parts = self.path.split("?")[0].strip("/").split("/")
            if parts[0] == "files":
                self._get_file(parts)
                return
            if self.path == "/jobs/next":
                if not self._authorized():
                    self._send(403, {"error": "bad token"})
                    return
                try:
                    epoch = self.headers.get('X-ToneRelay-Poller-Epoch')
                    catalog = self.headers.get('X-ToneRelay-Poller-Catalog')
                    if epoch is not None or catalog is not None:
                        if (not ipaddress.ip_address(self.client_address[0]).is_loopback
                                or not re.fullmatch(r'[1-9][0-9]{0,12}', epoch or '')
                                or not re.fullmatch(r'catalog-(?:md5|hash)-v1:[0-9a-f]{16,64}', catalog or '')):
                            self._send(400, {'error': 'invalid local Lightroom poller identity'})
                            return
                    job = queue.next_queued(int(epoch) if epoch is not None else None, catalog)
                except QueuePersistenceError:
                    self._send(503, {"error": "job persistence unavailable"})
                    return
                if job is not None:
                    # Resolve caller handles into bridge-chosen local paths here,
                    # after dequeue and before the plugin sees the job. See
                    # staging.inject_dispatch for why the bridge, not the caller,
                    # decides where files live.
                    try:
                        job = {**job, "params": staging.inject_dispatch(
                            job["command"], job.get("params") or {}, job["job_id"])}
                    except StagingError as exc:
                        try:
                            queue.complete(job["job_id"], {"ok": False, "error": str(exc)})
                        except QueuePersistenceError:
                            self._send(503, {"error": "job persistence unavailable"})
                            return
                        self._send(200, None)
                        return
                if (job is None and epoch is not None
                        and self.headers.get('X-ToneRelay-Wake') == '1'
                        and queue.wait_for_work(int(epoch), catalog)):
                    self._send(200, {'poll_again': True})
                    return
                self._send(200, job)  # legacy poller or superseded epoch
                return
            if self.path == '/jobs/status':
                if not self._authorized():
                    self._send(403, {'error': 'bad token'})
                    return
                self._send(200, queue.status())
                return
            if self.path.startswith('/jobs/lookup?'):
                if not self._authorized():
                    self._send(403, {'error': 'bad token'})
                    return
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                request_id = query.get('request_id', [''])[0]
                try:
                    uuid.UUID(request_id)
                except (ValueError, AttributeError):
                    self._send(400, {'error': 'invalid request_id'})
                    return
                self._send(200, {'jobs': queue.find_request(request_id)})
                return
            if self.path.startswith("/jobs/"):
                if not self._authorized():
                    self._send(403, {"error": "bad token"})
                    return
                raw_wait = self.headers.get("X-ToneRelay-Wait-Ms", "")
                wait_ms = min(250, int(raw_wait)) if re.fullmatch(r"[0-9]{1,3}", raw_wait) else 0
                job = queue.get(self.path.rsplit("/", 1)[-1], wait_ms=wait_ms)
                if job is None:
                    self._send(404, {"error": "unknown job"})
                else:
                    self._send(200, job)
                return
            self._send(404, {"error": "not found"})

        def _get_file(self, parts: list[str]):
            """Serve staged bytes.

            Files and job details use the same configured token. Both carry
            user data; health is the only unauthenticated diagnostic read.
            Without a configured token this remains a local development service.
            """
            if not self._authorized():
                self._send(403, {"error": "bad token"})
                return
            try:
                if len(parts) == 3 and parts[2] == "output":
                    name, data = staging.read_output(parts[1])
                    self._send_bytes(200, name, data)
                    return
                if len(parts) == 4 and parts[2] == "input":
                    path = staging.resolve_input(parts[1], parts[3])
                    self._send_bytes(200, path.name, path.read_bytes())
                    return
            except StagingError as exc:
                self._send(404, {"error": str(exc)})
                return
            self._send(404, {"error": "not found"})

        def _post_file(self):
            """Accept raw bytes and stage them, returning a stage id.

            The body is the file itself and the name rides in the query string --
            no multipart parsing here. The bridge only ever needs "these bytes,
            called this", and keeping the transport dumb means the file route has
            one job: put bytes on the disk Lightroom can see.
            """
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            name = ""
            for pair in query.split("&"):
                key, _, value = pair.partition("=")
                if key == "name":
                    name = urllib.parse.unquote_plus(value)
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._send(400, {"error": "empty upload"})
                return
            if length > MAX_UPLOAD_BYTES:
                self._send(413, {"error": f"upload exceeds {MAX_UPLOAD_BYTES} bytes"})
                return
            data = self.rfile.read(length)
            stage_id = staging.create_stage()
            stored = staging.put_input(stage_id, name, data)
            self._send(200, {"stage_id": stage_id, "name": stored.name, "bytes": len(data)})

        def do_POST(self):
            if self.path.startswith('/requests/') and self.path.endswith('/cancel'):
                if not self._authorized():
                    self._send(403, {'error': 'bad token'})
                    return
                try:
                    request_id = self.path.split('/')[2]
                    try:
                        uuid.UUID(request_id)
                    except ValueError as exc:
                        raise RequestValidationError("invalid_request_id", "The cancellation URL must contain a request UUID.",
                                                     field="request_id") from exc
                    body = self._read_json()
                    for field in ('photo_uuid', 'catalog_identity'):
                        if not isinstance(body.get(field), str) or not body[field]:
                            raise invalid_field(body, field, "a non-empty string")
                    result = queue.cancel_request(request_id, body['photo_uuid'], body['catalog_identity'])
                except RequestValidationError as exc:
                    self._send(400, exc.body)
                    return
                except ValueError as exc:
                    self._send(400, {"error": str(exc), "code": "cancellation_scope_mismatch",
                                     "fields": ["photo_uuid", "catalog_identity"]})
                    return
                except QueuePersistenceError:
                    self._send(503, {'error': 'job persistence unavailable'})
                    return
                self._send(200, result)
                return
            parts = self.path.split("?")[0]
            # Guard every POST that accepts a command, moves bytes, or mutates
            # service state. /jobs is the one that matters most: it is how
            # commands reach Lightroom, so leaving it open would make binding a
            # LAN address equivalent to publishing an unauthenticated write
            # channel. /files carries the user's photographs. Inert while no
            # token is configured, which keeps loopback development unchanged.
            if (parts in ("/jobs", "/echo", "/log") or parts == "/files"
                    or parts.startswith("/files/")) and not self._authorized():
                self._send(403, {"error": "bad token"})
                return
            if parts == "/files":
                self._post_file()
                return
            if parts == "/echo":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                self._send(200, {"echo": raw.decode("utf-8", "replace")})
                return
            if parts == "/log":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8", "replace")
                try:
                    LOG_DIR.mkdir(parents=True, exist_ok=True)
                    with (LOG_DIR / "plugin.log").open("a", encoding="utf-8") as fh:
                        fh.write(raw.rstrip("\n") + "\n")
                except OSError:
                    pass
                self._send(200, {"ok": True})
                return
            if self.path == "/jobs":
                try:
                    body = self._read_json()
                    command = body.get("command")
                    if not isinstance(command, str) or not command:
                        raise invalid_field(body, "command", "a non-empty string")
                    params = body.get("params", {})
                    if not isinstance(params, dict):
                        raise invalid_field(body, "params", "a JSON object")
                    group = body.get("group")
                    if group is not None and (not isinstance(group, str) or not group):
                        raise invalid_field(body, "group", "a non-empty string")
                    if command == BATCH_COMMAND:
                        _validate_batch(params)
                    elif command == "get_develop_snapshot" and "raw_handoff" in params:
                        if (params["raw_handoff"] is not True or not is_loopback(self.server.server_address[0])
                                or not is_loopback(self.client_address[0])):
                            raise ValueError("RAW handoff requires explicit true and a loopback-only Bridge")
                    elif command in SIDECAR_COMMANDS:
                        validate_request(command, params)
                    elif command == NATIVE_MASK_COMMAND:
                        validate_native_mask(params)
                except RequestValidationError as exc:
                    self._send(400, exc.body)
                    return
                except SidecarError as exc:
                    self._send(400, {"error": exc.code, "code": exc.code, "message": str(exc), "field": "params"})
                    return
                except ValueError as exc:
                    self._send(400, {"error": str(exc), "code": "invalid_command_params", "field": "params"})
                    return
                # Reclaim abandoned staging here: submitting a job is the one
                # moment we know a caller is active. Bytes are only ever
                # collected by an explicit GET, so nothing else would ever
                # trigger the sweep -- without this the staging dir grows
                # without bound. Best-effort: a sweep failure must not refuse
                # the caller's command.
                try:
                    staging.prune()
                except OSError:
                    pass
                try:
                    job_id = queue.submit(command, params, group=group)
                except QueueCapacityError:
                    self._send(429, {'error': 'queue_full', 'retry_after_seconds': 2, 'submitted': False})
                    return
                except QueuePersistenceError:
                    self._send(503, {"error": "job persistence unavailable"})
                    return
                except ValueError as exc:
                    self._send(409, {"error": str(exc)})
                    return
                self._send(200, {"job_id": job_id})
                return
            if self.path.startswith("/jobs/") and self.path.endswith("/result"):
                if not self._authorized():
                    self._send(403, {"error": "bad token"})
                    return
                job_id = self.path.split("/")[2]
                try:
                    body = self._read_json()
                    if type(body.get("ok")) is not bool:
                        raise invalid_field(body, "ok", "a boolean")
                    if body.get("data") is not None and not isinstance(body["data"], dict):
                        raise invalid_field(body, "data", "a JSON object")
                except RequestValidationError as exc:
                    self._send(400, exc.body)
                    return
                receipt = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                # For commands that produce a file, confirm the plugin wrote into
                # the directory this bridge picked before the job is allowed to
                # look successful. The path invariant lives here now, not on the
                # workbench -- see Staging.verify_output.
                job = queue.get(job_id)
                if job is not None and job.get("command") in OUTPUT_COMMANDS and body.get("ok"):
                    data = dict(body.get("data") or {})
                    reported = data.get("output_path")
                    try:
                        staging.verify_output(job_id, reported)
                    except StagingError as exc:
                        body = {"ok": False, "error": str(exc)}
                    else:
                        # Hand back a name, not a path. The path the plugin
                        # reported is meaningful only on the machine Lightroom
                        # runs on; publishing it would invite a remote caller to
                        # use it and be silently wrong. The caller asks for "the
                        # output of this job" via GET /files/<output_ref>/output.
                        data.pop("output_path", None)
                        data["output_ref"] = job_id
                        body = {"ok": True, "data": data}
                elif job is not None and job.get("command") == BATCH_COMMAND and body.get("ok"):
                    # The same path invariant applied per batch entry: any
                    # entry that produced a file must have written it into the
                    # job's staged output directory. The raw path is stripped
                    # for the same reason as above.
                    try:
                        body = _verify_batch_outputs(staging, job_id, body)
                    except StagingError as exc:
                        body = {"ok": False, "error": str(exc)}
                try:
                    finalizer = None
                    if job is not None and job.get("command") in SIDECAR_COMMANDS:
                        finalizer = lambda record, result: finalize_result(
                            record["command"], record["params"], result,
                            queue._log_dir / "sidecar-backups", job_id)
                    completable = queue.complete(job_id, body, finalize=finalizer, receipt=receipt)
                except QueuePersistenceError:
                    self._send(503, {"error": "job persistence unavailable"})
                    return
                if not completable:
                    self._send(409, {"error": "job not completable"})
                    return
                self._send(200, {"ok": True})
                return
            self._send(404, {"error": "not found"})

    server = ThreadingHTTPServer((host, port), Handler)
    server.job_queue = queue  # type: ignore[attr-defined]
    server.staging = staging  # type: ignore[attr-defined]
    return server


def run(port: int = PORT, host: str = HOST):
    # One queue owner per data root, including manually deployed services on
    # different ports. Acquire before loading/recovering the journal.
    with bridge_lock(LOG_DIR / ".owner.lock", timeout=0):
        _serve(port, host)


def _serve(port: int, host: str):
    server = make_server(port=port, host=host)
    bound_host, bound_port = server.server_address[:2]
    show_bridge_startup(bound_host, bound_port, DATA_ROOT, LOG_DIR)
    print(f"lr-ops listening on http://{host}:{port} (Ctrl+C to stop)")
    if not is_loopback(bound_host):
        if (_BRIDGE["token"] if _BRIDGE else os.environ.get("LR_XMP_MIMIC_LOCAL_TOKEN")):
            print("  configured token required")
        else:
            print("  WARNING: bound to a non-loopback address with NO token set.")
            print("           Anyone who can reach this port can drive Lightroom.")
            print("           Configure a Bridge token before exposing it.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
